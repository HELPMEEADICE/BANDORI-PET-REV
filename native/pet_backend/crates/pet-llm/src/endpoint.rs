use crate::{Event, Request, Result};
use reqwest::Url;
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}
const GOOGLE: &str = "generativelanguage.googleapis.com";

pub fn api_url(base: &str, mode: &str) -> Result<Url> {
    let mut url = Url::parse(base).map_err(|_| "请先在设置中配置有效的模型 API 地址")?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("Invalid API URL".into());
    }
    let google = url.host_str() == Some(GOOGLE);
    let suffix = match mode {
        "models" => "models",
        "responses" if !google => "responses",
        "responses" | "chat/completions" => "chat/completions",
        _ => return Err("Invalid API mode".into()),
    };
    let path = url.path().trim_end_matches('/');
    let root = path
        .strip_suffix("/chat/completions")
        .or_else(|| path.strip_suffix("/responses"))
        .or_else(|| path.strip_suffix("/models"))
        .unwrap_or(path);
    let root = if google && (!root.ends_with("/openai") || mode == "models") {
        "/v1beta/openai"
    } else {
        root
    };
    url.set_path(&format!("{root}/{suffix}"));
    Ok(url)
}

pub struct Endpoint {
    url: Url,
    pub model: String,
    key: String,
    pub responses: bool,
    google: bool,
    thinking: Option<bool>,
}

impl Endpoint {
    pub fn new(cfg: &Value, aux: bool) -> Result<Self> {
        let setting = |field: &str| {
            let value = string(&cfg[format!("llm_aux_{field}")]);
            if aux && !value.is_empty() {
                value.to_owned()
            } else {
                string(&cfg[format!("llm_{field}")]).to_owned()
            }
        };
        let mode = if !aux && cfg["llm_api_mode"] == "responses" {
            "responses"
        } else {
            "chat/completions"
        };
        let url = api_url(&setting("api_url"), mode)?;
        let google = url.host_str() == Some(GOOGLE);
        let responses = !google && mode == "responses";
        let model = setting("model_id");
        if model.is_empty() {
            return Err("请先在设置中配置模型 ID".into());
        }
        let key = setting("api_key");
        if key.is_empty() && !matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]")) {
            return Err("请先在设置中配置模型 API 密钥".into());
        }
        let thinking = cfg[if aux {
            "llm_aux_enable_thinking"
        } else {
            "llm_enable_thinking"
        }]
        .as_bool();
        Ok(Self {
            url,
            model,
            key,
            responses,
            google,
            thinking,
        })
    }

    pub fn request(&self, body: Value) -> Result<Request> {
        self.authorized_request(Some(body))
    }

    /// The chat tool loop retains the request for possible follow-ups. Share
    /// even large image parts until the transport has finished with them.
    pub fn start_shared(&self, body: Arc<Value>) -> Result<crate::Stream> {
        let mut request = self.authorized_request(None)?;
        request.stream = body["stream"] == true;
        request.start_inner(Some(body))
    }

    fn authorized_request(&self, body: Option<Value>) -> Result<Request> {
        let mut request = Request::new(self.url.as_str(), body)?;
        if !self.key.is_empty() {
            request
                .headers
                .insert("Authorization".into(), format!("Bearer {}", self.key));
        }
        request
            .headers
            .insert("User-Agent".into(), crate::OPENAI_COMPAT_USER_AGENT.into());
        request.tags = true;
        Ok(request)
    }

    pub async fn generate(&self, messages: Value) -> Result<String> {
        let mut body = json!({"model":self.model,"stream":false});
        body["messages"] = messages;
        if let Some(enable) = self.thinking.filter(|_| !self.google) {
            if !self.model.to_ascii_lowercase().contains("deepseek") {
                body["enable_thinking"] = json!(enable);
            }
            body["thinking"] = json!({"type":if enable{"enabled"}else{"disabled"}});
        }
        let mut req = self.request(body)?;
        req.total = Duration::from_secs(45);
        let value = match req.start()?.recv().await {
            Some(Event::Json(v)) => v,
            Some(Event::Error(e)) => return Err(e),
            Some(Event::Http(code, _)) => return Err(format!("HTTP {code}")),
            _ => return Err("辅助模型请求取消".into()),
        };
        let (text, _) =
            crate::split_thinking(string(&value["choices"][0]["message"]["content"]), "");
        if text.is_empty() {
            return Err("辅助模型未返回内容".into());
        }
        Ok(text)
    }

    pub fn body(&self, messages: Vec<Value>) -> Value {
        self.body_with_continuation(messages, "")
    }

    /// A Gemini-compatible request cannot end in an assistant prefill.
    /// Preserve the caller's localized group instruction when supplied.
    pub fn body_with_continuation(&self, mut messages: Vec<Value>, continuation: &str) -> Value {
        let mut body = json!({"model":self.model,"stream":true});
        if self.responses {
            let mut system = if messages.is_empty() {
                Value::Null
            } else {
                messages.remove(0)
            };
            body["instructions"] = system
                .get_mut("content")
                .map(Value::take)
                .unwrap_or_default();
            for msg in &mut messages {
                if let Some(obj) = msg.as_object_mut() {
                    obj.remove("reasoning_content");
                }
                if let Some(parts) = msg["content"].as_array_mut() {
                    for part in parts {
                        if !part.is_object() {
                            continue;
                        }
                        if part["type"] == "image_url" {
                            let url = part
                                .get_mut("image_url")
                                .and_then(|v| v.get_mut("url"))
                                .map(Value::take)
                                .unwrap_or_default();
                            *part = json!({"type":"input_image"});
                            part["image_url"] = url;
                        } else {
                            part["type"] = json!("input_text")
                        }
                    }
                }
            }
            body["input"] = Value::Array(messages);
            if let Some(enabled) = self.thinking {
                body["reasoning"] = json!({"effort":if enabled{"medium"}else{"none"}})
            }
        } else {
            if self.google
                && messages.last().is_some_and(|last| {
                    last["role"] == "assistant" && !string(&last["content"]).is_empty()
                })
            {
                let content = match continuation.trim() {
                    "" => "请自然承接上面的对话继续回复。",
                    text => text,
                };
                messages.push(json!({"role":"user","content":content}));
            }
            let deepseek = self.model.to_ascii_lowercase().contains("deepseek");
            if !deepseek {
                for message in &mut messages {
                    if let Some(fields) = message.as_object_mut() {
                        fields.remove("reasoning_content");
                    }
                }
            }
            body["messages"] = Value::Array(messages);
            if self.url.host_str() == Some("api.openai.com") {
                body["stream_options"] = json!({"include_usage":true})
            }
            if let Some(enabled) = self.thinking.filter(|_| !self.google) {
                if !deepseek {
                    body["enable_thinking"] = json!(enabled)
                }
                body["thinking"] = json!({"type":if enabled{"enabled"}else{"disabled"}});
                if enabled {
                    body["reasoning_effort"] = json!("medium")
                }
            }
        }
        body
    }
}

#[test]
fn provider_mapping() {
    let cfg = json!({"llm_api_url":"https://generativelanguage.googleapis.com/v1","llm_api_key":"dummy","llm_model_id":"test","llm_enable_thinking":true,"llm_api_mode":"responses"});
    let ep = Endpoint::new(&cfg, false).unwrap();
    assert_eq!(ep.url.path(), "/v1beta/openai/chat/completions");
    assert!(ep.body(vec![]).get("thinking").is_none());
    let mut cfg = cfg;
    cfg["llm_api_url"] = json!("http://localhost/v1/chat/completions?x=1");
    let ep = Endpoint::new(&cfg, false).unwrap();
    assert_eq!(ep.url.as_str(), "http://localhost/v1/responses?x=1");
    let v = ep.body(vec![
        json!({"content":"rules"}),
        json!({"role":"user","content":[{"type":"image_url","image_url":{"url":"data:x"}}]}),
    ]);
    assert_eq!(v["input"][0]["content"][0]["image_url"], "data:x");
    assert_eq!(v["instructions"], "rules");
}

#[test]
fn responses_moves_large_inputs_without_duplicating_their_storage() {
    let cfg = json!({"llm_api_url":"http://localhost/v1", "llm_api_key":"test", "llm_model_id":"test", "llm_api_mode":"responses"});
    let ep = Endpoint::new(&cfg, false).unwrap();
    let messages = vec![
        json!({"content":"rules".repeat(4096)}),
        json!({"role":"user","content":[{"type":"image_url","image_url":{"url":"x".repeat(1<<20)}}]}),
    ];
    let rules = messages[0]["content"].as_str().unwrap().as_ptr();
    let image = messages[1]["content"][0]["image_url"]["url"]
        .as_str()
        .unwrap()
        .as_ptr();
    let body = ep.body(messages);
    assert_eq!(body["instructions"].as_str().unwrap().as_ptr(), rules);
    assert_eq!(
        body["input"][0]["content"][0]["image_url"]
            .as_str()
            .unwrap()
            .as_ptr(),
        image
    );
    assert!(ep.body(vec![])["instructions"].is_null());
}
