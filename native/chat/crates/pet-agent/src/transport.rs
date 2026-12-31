use crate::{
    string, text,
    usage::{self, Usage},
    Reply, Result,
};
use pet_llm::{Endpoint, Event, Request};
use serde_json::{json, Value};
use std::time::Duration;

pub(crate) const USER_AGENT:&str="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

pub(crate) fn configure(request: &mut Request, timeout: Duration) {
    request
        .headers
        .insert("User-Agent".into(), USER_AGENT.into());
    request.first = timeout;
    request.total = timeout;
    request.idle = timeout;
}

fn category(status: u16) -> &'static str {
    match status {
        401 | 403 => "api_key",
        402 | 429 => "quota",
        404 => "model_not_found",
        408 | 502..=504 => "network",
        _ => "provider",
    }
}

pub(crate) fn http_error(status: u16) -> String {
    format!("HTTP {status} ({})", category(status))
}

pub fn http_message(language: &str, status: u16, class: &str) -> String {
    let kind = match class {
        "quota" | "api_key" | "model_not_found" | "network" => class,
        _ => category(status),
    };
    let translation = crate::translation(language, &format!("LLMErrorHint.{kind}"))
        .or_else(|| crate::translation(language, "LLMErrorHint.unknown"))
        .unwrap_or_default();
    format!("HTTP {status}\n\n{translation}")
}

pub(crate) async fn json_response(request: Request) -> Result<Value> {
    match request.start()?.recv().await {
        Some(Event::Json(v)) => Ok(v),
        Some(Event::Http(status, _)) => Err(http_error(status)),
        Some(Event::Error(e)) => Err(e),
        _ => Err("模型请求已取消".into()),
    }
}

/// Unlike the desktop editor, Python's reminder, vision and OneBot paths use
/// non-stream Chat Completions even when Responses is configured for Chat.
pub(crate) fn nonstream(
    cfg: &Value,
    aux: bool,
    messages: Vec<Value>,
    timeout: Duration,
    allow_thinking: bool,
) -> Result<Request> {
    let mut settings = json!({});
    for key in [
        "llm_api_url",
        "llm_api_key",
        "llm_model_id",
        "llm_aux_api_url",
        "llm_aux_api_key",
        "llm_aux_model_id",
    ] {
        settings[key] = cfg[key].clone();
    }
    if allow_thinking {
        let key = if aux {
            "llm_aux_enable_thinking"
        } else {
            "llm_enable_thinking"
        };
        settings[key] = cfg[key].clone();
    }
    let ep = Endpoint::new(&settings, aux)?;
    let mut body = ep.body(messages);
    body["stream"] = json!(false);
    if let Some(obj) = body.as_object_mut() {
        obj.remove("stream_options");
    }
    if !ep.model.to_ascii_lowercase().contains("deepseek") {
        for item in body["messages"].as_array_mut().into_iter().flatten() {
            if let Some(obj) = item.as_object_mut() {
                obj.remove("reasoning_content");
            }
        }
    }
    let mut req = ep.request(body)?;
    let thinking = if aux {
        "llm_aux_enable_thinking"
    } else {
        "llm_enable_thinking"
    };
    if req.url.host_str() == Some("generativelanguage.googleapis.com") && settings[thinking] == true
    {
        if let Some(body) = req.body.as_mut() {
            body["reasoning_effort"] = json!("medium");
        }
    }
    configure(&mut req, timeout);
    Ok(req)
}

pub(crate) fn parse_reply(value: &Value, input_tokens: u64) -> Result<Reply> {
    let msg = &value["choices"][0]["message"];
    let raw = msg["content"]
        .as_str()
        .ok_or("API returned empty choices")?;
    let supplied = ["reasoning_content", "reasoning", "thinking"]
        .into_iter()
        .find_map(|k| msg[k].as_str().filter(|s| !s.is_empty()))
        .unwrap_or_default();
    let (content, reasoning) = text::split_thinking(raw, supplied);
    let actions = text::actions(&content);
    let text = text::strip_actions(&content);
    let mut usage = Usage::normalize(&value["usage"]);
    if usage.total_tokens == 0 {
        let output_tokens = usage::text(raw) + usage::text(supplied);
        usage = Usage {
            input_tokens,
            output_tokens,
            total_tokens: input_tokens.saturating_add(output_tokens),
            estimated: true,
        };
    }
    Ok(Reply {
        text,
        reasoning,
        actions,
        usage: json!(usage),
    })
}

pub async fn complete(
    cfg: &Value,
    aux: bool,
    messages: Vec<Value>,
    timeout: Duration,
) -> Result<Reply> {
    let req = nonstream(cfg, aux, messages, timeout, true)?;
    let tokens = req.body.as_ref().map(usage::request).unwrap_or_default();
    parse_reply(&json_response(req).await?, tokens)
}

pub(crate) fn observation_messages(images: &[&str], prompt: &str) -> Vec<Value> {
    let question = if prompt.is_empty() {
        "请看这张图片。"
    } else {
        prompt
    };
    let mut content = vec![json!({"type":"text","text":format!("用户原始问题：\n{question}")})];
    content.extend(
        images
            .iter()
            .filter(|s| !s.is_empty())
            .map(|url| json!({"type":"image_url","image_url":{"url":url}})),
    );
    vec![
        json!({"role":"system","content":concat!(
            "你是视觉理解助手。请根据图片内容和用户原始问题，提取主模型回答所需的视觉信息。",
            "只输出客观、紧凑的中文观察结果；如果用户问题需要读字、识别界面、描述人物、比较差异或定位元素，",
            "请把相关细节写清楚。不要编造看不到的内容。"
        )}),
        json!({"role":"user","content":content}),
    ]
}

/// For images explicitly supplied by the user. Automatic screen capture must
/// instead use Agent::screen with its per-write consent checks.
pub async fn vision(
    cfg: &Value,
    aux: bool,
    images: &[&str],
    prompt: &str,
    timeout: Duration,
) -> Result<String> {
    if images.iter().all(|s| s.is_empty()) || (aux && string(&cfg["llm_aux_model_id"]).is_empty()) {
        return Err("缺少视觉输入或辅助模型".into());
    }
    let req = nonstream(
        cfg,
        aux,
        observation_messages(images, prompt),
        timeout,
        true,
    )?;
    let data = json_response(req).await?;
    let content = string(&data["choices"][0]["message"]["content"]);
    let clean = text::split_thinking(content, "").0;
    if clean.is_empty() {
        return Err("视觉模型未返回内容".into());
    }
    Ok(clean)
}
