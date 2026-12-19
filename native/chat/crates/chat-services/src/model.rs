use crate::commands::Command;
use crate::{
    config::string, stream::Output, tools::Tools, ChatService, Conversation, Message, ReplyEvent,
    Result,
};
use reqwest::{Client, Url};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
        Arc,
    },
    time::Duration,
};
use tokio::sync::watch;

#[derive(Clone)]
pub struct CancelToken {
    cancel: watch::Sender<bool>,
    pub(crate) stop_recording: Arc<AtomicBool>,
}

impl CancelToken {
    pub(crate) fn new() -> Self {
        Self {
            cancel: watch::channel(false).0,
            stop_recording: Arc::default(),
        }
    }
    pub fn cancel(&self) {
        self.cancel.send_replace(true);
    }
    pub fn finish_recording(&self) {
        self.stop_recording.store(true, Ordering::Release)
    }
    pub fn is_cancelled(&self) -> bool {
        *self.cancel.borrow()
    }
    pub(crate) async fn cancelled(&self) {
        let mut receiver = self.cancel.subscribe();
        let _ = receiver.wait_for(|&cancelled| cancelled).await;
    }
}

pub(crate) fn runtime() -> Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|e| e.to_string())
}
pub(crate) fn client() -> Result<Client> {
    Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(20))
        .read_timeout(Duration::from_secs(180))
        .user_agent("BANDORI-PET-REV")
        .build()
        .map_err(|e| e.to_string())
}
pub(crate) fn network_error(e: reqwest::Error) -> String {
    e.without_url().to_string()
}

pub(crate) struct Endpoint {
    url: Url,
    model: String,
    key: String,
    responses: bool,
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
        let mut url =
            Url::parse(&setting("api_url")).map_err(|_| "请先在设置中配置有效的模型 API 地址")?;
        if !matches!(url.scheme(), "http" | "https") {
            return Err("模型地址必须使用 HTTP 或 HTTPS".into());
        }
        let google = url.host_str() == Some("generativelanguage.googleapis.com");
        let responses = !aux && !google && cfg["llm_api_mode"] == "responses";
        let path = url.path().trim_end_matches('/');
        let root = path
            .strip_suffix("/chat/completions")
            .or_else(|| path.strip_suffix("/responses"))
            .unwrap_or(path);
        let root = if google && !root.ends_with("/openai") {
            "/v1beta/openai"
        } else {
            root
        };
        url.set_path(&format!(
            "{root}/{}",
            if responses {
                "responses"
            } else {
                "chat/completions"
            }
        ));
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

    fn request(&self, client: &Client, body: &Value) -> reqwest::RequestBuilder {
        let req = client.post(self.url.clone()).json(body);
        if self.key.is_empty() {
            req
        } else {
            req.bearer_auth(&self.key)
        }
    }

    pub async fn generate(&self, client: &Client, messages: Value) -> Result<String> {
        let mut body = json!({"model":self.model,"messages":messages,"stream":false});
        if let Some(enable) = self.thinking.filter(|_| !self.google) {
            if !self.model.to_ascii_lowercase().contains("deepseek") {
                body["enable_thinking"] = json!(enable);
            }
            body["thinking"] = json!({"type":if enable{"enabled"}else{"disabled"}});
        }
        let response = self
            .request(client, &body)
            .timeout(Duration::from_secs(45))
            .send()
            .await
            .and_then(|r| r.error_for_status())
            .map_err(network_error)?;
        let value = response.json::<Value>().await.map_err(network_error)?;
        let text = string(&value["choices"][0]["message"]["content"]);
        if text.is_empty() {
            return Err("辅助模型未返回内容".into());
        }
        Ok(text.to_string())
    }

    fn body(&self, mut messages: Vec<Value>) -> Value {
        let mut body = json!({"model":self.model,"stream":true});
        if self.responses {
            let system = messages.remove(0);
            body["instructions"] = system["content"].clone();
            for msg in &mut messages {
                msg.as_object_mut().unwrap().remove("reasoning_content");
                if let Some(parts) = msg["content"].as_array_mut() {
                    for part in parts {
                        if part["type"] == "image_url" {
                            *part =
                                json!({"type":"input_image","image_url":part["image_url"]["url"]})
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
            body["messages"] = Value::Array(messages);
            if self.url.host_str() == Some("api.openai.com") {
                body["stream_options"] = json!({"include_usage":true})
            }
            if let Some(enabled) = self.thinking.filter(|_| !self.google) {
                if !self.model.to_lowercase().contains("deepseek") {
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

type Reply = (CancelToken, Receiver<ReplyEvent>);
enum Input {
    Send(String, Vec<Value>),
    Retry(i64, Option<String>),
}

#[derive(Copy, Clone, PartialEq)]
enum Source {
    Local,
    Desktop,
    Compact,
    Companion,
}

fn emit(tx: &Sender<ReplyEvent>, event: ReplyEvent) -> Result<()> {
    tx.send(event).map_err(|_| "聊天窗口已关闭".into())
}

impl ChatService {
    /// Only the main editor's original, unmodified draft may grant a request
    /// access to locally enabled computer tools. Host/IPC sends use send().
    pub fn send_local(&self, conv: &Conversation, text: String, attachments: Vec<Value>) -> Reply {
        self.start(conv, Input::Send(text, attachments), Source::Local)
    }

    pub fn send(&self, conv: &Conversation, text: String, attachments: Vec<Value>) -> Reply {
        self.start(conv, Input::Send(text, attachments), Source::Desktop)
    }
    pub fn send_compact(
        &self,
        conv: &Conversation,
        text: String,
        attachments: Vec<Value>,
    ) -> Reply {
        self.start(conv, Input::Send(text, attachments), Source::Compact)
    }
    pub fn send_remote(&self, conv: &Conversation, text: String) -> Reply {
        self.start(conv, Input::Send(text, vec![]), Source::Companion)
    }
    pub fn retry_remote(&self, conv: &Conversation, user_message_id: i64) -> Reply {
        self.start(conv, Input::Retry(user_message_id, None), Source::Companion)
    }
    pub fn retry(&self, conv: &Conversation, user_message_id: i64) -> Reply {
        self.start(conv, Input::Retry(user_message_id, None), Source::Desktop)
    }
    pub fn edit_and_retry(&self, conv: &Conversation, user_message_id: i64, text: String) -> Reply {
        self.start(
            conv,
            Input::Retry(user_message_id, Some(text)),
            Source::Desktop,
        )
    }
    fn start(&self, conv: &Conversation, input: Input, source: Source) -> Reply {
        let (tx, rx) = mpsc::channel();
        let token = CancelToken::new();
        let cancel = token.clone();
        let service = self.clone();
        let conv = conv.clone();
        std::thread::spawn(move || {
            let result=runtime().and_then(|rt|rt.block_on(async {
                tokio::select!{
                    biased;
                    _=cancel.cancelled()=>Ok(ReplyEvent::Cancelled),
                    result=service.run(&conv,input,source,&tx,&cancel)=>if cancel.is_cancelled(){Ok(ReplyEvent::Cancelled)}else{result.map(|_|ReplyEvent::Done)},
                }
            }));
            let _ = tx.send(result.unwrap_or_else(ReplyEvent::Error));
        });
        (token, rx)
    }

    fn save_input(&self, conv: &Conversation, input: Input) -> Result<Message> {
        match input {
            Input::Send(text, attachments) => {
                if attachments
                    .iter()
                    .any(|v| self.safe_attachment(v).is_none())
                {
                    return Err("附件失效，请重新添加".into());
                }
                let mut content = text.trim().to_owned();
                if content.is_empty() {
                    if attachments.is_empty() {
                        return Err("消息不能为空".into());
                    }
                    content = if attachments.iter().all(|a| a["type"] == "image") {
                        "请看这张图片。"
                    } else {
                        "请查看这些附件。"
                    }
                    .into();
                }
                self.insert(
                    conv,
                    Message {
                        role: "user".into(),
                        content,
                        attachments,
                        ..Default::default()
                    },
                )
            }
            Input::Retry(id, replacement) => {
                let mut msg = self.message(conv, id)?;
                if msg.role != "user" {
                    return Err("请从用户消息重新生成".into());
                }
                if let Some(text) = replacement {
                    self.edit_message(conv, id, &text)?;
                    msg.content = text.trim().into();
                }
                self.delete_from(conv, id, false)?;
                Ok(msg)
            }
        }
    }

    async fn plan_speakers(
        &self,
        cfg: &Value,
        conv: &Conversation,
        client: &Client,
    ) -> Result<Vec<String>> {
        let endpoint = Endpoint::new(cfg, true)?;
        let members = conv
            .members
            .iter()
            .map(|k| json!({"key":k,"name":self.display_name(k)}))
            .collect::<Vec<_>>();
        let recent = self
            .history(conv, None, 12)?
            .iter()
            .map(|m| json!({"role":m.role,"content":self.stored_content(conv,m)}))
            .collect::<Vec<_>>();
        let raw=endpoint.generate(client,json!([
            {"role":"system","content":"根据群聊内容安排谁接话，只输出 JSON {\"speakers\":[\"角色key\"]}，最多六次，不生成对话。"},
            {"role":"user","content":json!({"members":members,"history":recent}).to_string()}
        ])).await?;
        let data = raw
            .find('{')
            .zip(raw.rfind('}'))
            .and_then(|(a, b)| raw.get(a..=b))
            .ok_or("无法解析群聊发言顺序")?;
        let value: Value = serde_json::from_str(data).map_err(|e| e.to_string())?;
        let plan: Vec<_> = value["speakers"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|id| {
                conv.members
                    .iter()
                    .find(|k| id == k.as_str() || id == self.display_name(k))
                    .cloned()
            })
            .take(6)
            .collect();
        if plan.is_empty() {
            return Err("无发言角色".into());
        }
        Ok(plan)
    }

    async fn run(
        &self,
        conv: &Conversation,
        input: Input,
        source: Source,
        tx: &Sender<ReplyEvent>,
        cancel: &CancelToken,
    ) -> Result<()> {
        if source == Source::Companion && conv.is_group() {
            return Err("GROUP_UNSUPPORTED".into());
        }
        let mut cfg = self.settings()?;
        if source == Source::Companion {
            cfg["chat_integration_include_context"] = json!(false);
        }
        let mut auto = None;
        if let Input::Send(text, attachments) = &input {
            if source != Source::Companion && attachments.is_empty() {
                self.args(conv)?;
                match self.command(conv, text)? {
                    Command::Message => {}
                    Command::Notify { text, settings } => {
                        return emit(tx, ReplyEvent::Local { text, settings })
                    }
                    Command::Auto(topic) => auto = Some(topic),
                }
            }
        }
        let endpoint = Endpoint::new(&cfg, false)?;
        let client = client()?;
        let user = if let Some(topic) = &auto {
            emit(
                tx,
                ReplyEvent::Local {
                    text: format!("已开启自动聊天模式。{topic}"),
                    settings: Value::Null,
                },
            )?;
            Message::default()
        } else {
            // A companion may resume an unanswered user turn. It cannot
            // truncate history even if another window writes during dispatch.
            let user = match (source, input) {
                (Source::Companion, Input::Retry(id, None)) => self
                    .history(conv, None, 1)?
                    .pop()
                    .filter(|m| m.id == id && m.role == "user")
                    .ok_or("NOT_RETRYABLE")?,
                (Source::Companion, Input::Retry(..)) => return Err("NOT_RETRYABLE".into()),
                (_, input) => self.save_input(conv, input)?,
            };
            emit(tx, ReplyEvent::UserSaved(user.clone()))?;
            user
        };
        let mut tail = if auto.is_some() {
            self.history(conv, None, 1)?.pop()
        } else {
            Some(user.clone())
        };
        let mut tool_cfg = cfg.clone();
        let computer =
            source == Source::Local && auto.is_none() && cfg["computer_use_enabled"] == true;
        if computer {
            // Keep desktop screenshots and observations out of third-party
            // tool calls. Discovery itself can start external MCP programs.
            tool_cfg["llm_mcp_enabled"] = json!(false);
        }
        if conv.is_group() {
            tool_cfg["llm_auto_continue_enabled"] = json!(false);
        }
        let mut tools = Tools::new(
            &tool_cfg,
            &client,
            source == Source::Companion,
            endpoint.responses,
        )
        .await?;
        if computer {
            tools.bind_computer(&cfg);
        } else if matches!(source, Source::Desktop | Source::Local) {
            tools.bind_desktop_plugins(self);
        }
        for text in tools.warnings.drain(..) {
            emit(
                tx,
                ReplyEvent::Local {
                    text,
                    settings: Value::Null,
                },
            )?;
        }
        let rounds = if auto.is_some() { 30 } else { 1 };
        for round in 0..rounds {
            if round > 0 {
                tokio::time::sleep(Duration::from_millis(1500)).await;
            }
            let plan = if auto.is_some()
                && string(&cfg["llm_aux_model_id"]).is_empty()
                && string(&cfg["llm_aux_api_url"]).is_empty()
            {
                conv.members
                    .iter()
                    .cycle()
                    .skip(round % conv.members.len())
                    .take(2)
                    .cloned()
                    .collect()
            } else if conv.is_group() {
                self.plan_speakers(&cfg, conv, &client)
                    .await
                    .unwrap_or_else(|_| conv.members.iter().take(3).cloned().collect())
            } else {
                conv.members.clone()
            };
            for character in plan {
                if cancel.is_cancelled() {
                    return Ok(());
                }
                self.settings()?;
                emit(
                    tx,
                    ReplyEvent::Started {
                        character: character.clone(),
                    },
                )?;
                let mut messages =
                    self.messages(&cfg, conv, &character, source == Source::Compact, user.id)?;
                if computer {
                    let system = string(&messages[0]["content"]);
                    messages[0]["content"] = json!(format!(
                        "{system}\n\n{}",
                        crate::computer::instructions(&cfg)
                    ));
                }
                if let Some(topic) = &auto {
                    messages.push(json!({"role":"user","content":format!("【自动聊天】当前话题：{topic}。请和其他角色自然展开对话，不要提及用户或观众。")}));
                }
                let mut body = endpoint.body(messages);
                tools.apply(&mut body, endpoint.responses);
                let mut trace = json!({});
                let mut total = json!({"input_tokens":0,"output_tokens":0,"total_tokens":0});
                let mut calls = vec![];
                let max_tool_rounds = if tool_cfg["llm_auto_continue_enabled"] == true {
                    tool_cfg["llm_auto_continue_max_turns"]
                        .as_u64()
                        .unwrap_or(5)
                        .clamp(3, 20)
                } else {
                    3
                };
                let max_tool_rounds = max_tool_rounds.max(if computer { 8 } else { 3 });
                let mut tool_rounds = 0;
                let mut out = loop {
                    let result = async {
                        tools.verify_observations(self, cancel)?;
                        let response = endpoint
                            .request(&client, &body)
                            .send()
                            .await
                            .map_err(network_error)?;
                        Output::read(response, tx).await
                    }
                    .await;
                    let mut out = result.map_err(|e| {
                        if calls.is_empty() {
                            e
                        } else {
                            format!("{e}。已执行的工具不会回滚，请勿重复执行。")
                        }
                    })?;
                    if out.usage.is_object() {
                        let count = |name: &str, alias: &str| {
                            out.usage[name]
                                .as_u64()
                                .or_else(|| out.usage[alias].as_u64())
                                .unwrap_or_default()
                        };
                        let input = count("input_tokens", "prompt_tokens");
                        let output = count("output_tokens", "completion_tokens");
                        for (key, n) in [
                            ("input_tokens", input),
                            ("output_tokens", output),
                            (
                                "total_tokens",
                                out.usage["total_tokens"]
                                    .as_u64()
                                    .unwrap_or(input.saturating_add(output)),
                            ),
                        ] {
                            total[key] =
                                json!(total[key].as_u64().unwrap_or_default().saturating_add(n));
                        }
                        trace["llm_usage"] = total.clone();
                    }
                    if out.calls.is_empty() {
                        break out;
                    }
                    if tools.empty() || source == Source::Companion {
                        return Err("该请求不允许调用工具".into());
                    }
                    tool_rounds += 1;
                    if tool_rounds > max_tool_rounds || calls.len() + out.calls.len() > 32 {
                        return Err("工具调用次数超过上限".into());
                    }
                    for (index, call) in out.calls.iter_mut() {
                        if call.id.is_empty() {
                            call.id = format!("call_{}_{index}", calls.len())
                        }
                    }
                    if endpoint.responses {
                        if out.response_id.is_empty() {
                            return Err("模型未返回可关联的回复编号".into());
                        }
                        body["previous_response_id"] = json!(out.response_id);
                        body["input"] = json!([]);
                    } else {
                        let mut message = json!({"role":"assistant","content":out.text,"tool_calls":out.calls.values().map(|c|c.chat_json()).collect::<Vec<_>>()});
                        if !out.reasoning.is_empty()
                            && endpoint.model.to_lowercase().contains("deepseek")
                        {
                            message["reasoning_content"] = json!(out.reasoning);
                        }
                        body["messages"].as_array_mut().unwrap().push(message);
                    }
                    for call in out.calls.values() {
                        if cancel.is_cancelled() {
                            return Ok(());
                        }
                        let current = self.history(conv, None, 1)?.pop();
                        if current.as_ref().map(|m| (m.id, &m.content))
                            != tail.as_ref().map(|m| (m.id, &m.content))
                        {
                            return Err("会话已修改，已放弃工具调用".into());
                        }
                        let result = tools.execute(self, &client, call, cancel).await;
                        if let Some(message) = tools.poke.take() {
                            emit(
                                tx,
                                ReplyEvent::Poke {
                                    character: character.clone(),
                                    message,
                                },
                            )?;
                        }
                        let split = call.name == "continue_conversation"
                            && result.is_ok()
                            && !out.text.trim().is_empty();
                        let content = result.unwrap_or_else(|e| format!("工具调用失败：{e}"));
                        if let Some(settings) = tools.changes.take() {
                            emit(
                                tx,
                                ReplyEvent::Local {
                                    text: String::new(),
                                    settings,
                                },
                            )?;
                        }
                        if call.name.starts_with("computer_") {
                            // The keyboard/clipboard payload, observations and
                            // raw images are request-local, never chat history.
                            calls.push(json!({"name":call.name}));
                        } else {
                            calls.push(json!({"name":call.name,"arguments":call.arguments,"result":content}));
                        }
                        if split {
                            trace["tool_calls"] = json!(calls);
                            if !out.actions.is_empty() {
                                trace["actions"] = json!(out.actions)
                            }
                            let msg = self.commit_reply(
                                conv,
                                tail.as_ref(),
                                Message {
                                    role: "assistant".into(),
                                    character: character.clone(),
                                    content: out.text.trim().into(),
                                    reasoning: out.reasoning.trim().into(),
                                    tool_trace: trace,
                                    ..Default::default()
                                },
                                cancel,
                            )?;
                            tail = Some(msg.clone());
                            emit(tx, ReplyEvent::AssistantSaved(msg))?;
                            emit(
                                tx,
                                ReplyEvent::Started {
                                    character: character.clone(),
                                },
                            )?;
                            calls.clear();
                            trace = json!({});
                            total = json!({"input_tokens":0,"output_tokens":0,"total_tokens":0});
                            out.text.clear();
                        }
                        if endpoint.responses {
                            body["input"].as_array_mut().unwrap().push(json!({"type":"function_call_output","call_id":call.id,"output":content}));
                        } else {
                            body["messages"].as_array_mut().unwrap().push(
                                json!({"role":"tool","tool_call_id":call.id,"content":content}),
                            );
                        }
                    }
                    tools.append_observation(&mut body, endpoint.responses);
                    tools.apply(&mut body, endpoint.responses);
                };
                if cancel.is_cancelled() {
                    return Ok(());
                }
                if !calls.is_empty() {
                    trace["tool_calls"] = json!(calls)
                }
                out.sources.append(&mut tools.sources);
                if !out.sources.is_empty() {
                    trace["web_search_sources"] = json!(out.sources)
                }
                if !out.actions.is_empty() {
                    trace["actions"] = json!(out.actions)
                }
                if conv.is_group() {
                    for k in &conv.members {
                        let display = self.display_name(k);
                        for prefix in [
                            format!("【{display}】"),
                            format!("{display}："),
                            format!("{display}:"),
                        ] {
                            if let Some(body) = out.text.trim_start().strip_prefix(&prefix) {
                                out.text = body.trim().into();
                            }
                        }
                    }
                }
                let msg = self.commit_reply(
                    conv,
                    tail.as_ref(),
                    Message {
                        role: "assistant".into(),
                        character: character.clone(),
                        content: out.text.trim().into(),
                        reasoning: out.reasoning.trim().into(),
                        tool_trace: trace,
                        ..Default::default()
                    },
                    cancel,
                )?;
                tail = Some(msg.clone());
                if auto.is_none() {
                    let _ = self.update_memory(&cfg, conv, &user, &msg, &out.actions);
                }
                emit(tx, ReplyEvent::AssistantSaved(msg))?;
            }
        }
        if auto.is_some() {
            emit(
                tx,
                ReplyEvent::Local {
                    text: "自动聊天已达到最大轮次 (30)，已自动停止。".into(),
                    settings: Value::Null,
                },
            )?;
        }
        Ok(())
    }
}
