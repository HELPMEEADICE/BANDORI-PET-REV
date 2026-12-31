use crate::commands::Command;
use crate::{config::string, tools::Tools, ChatService, Conversation, Message, ReplyEvent, Result};
use pet_agent::usage::{self, Usage};
use reqwest::Client;
use serde_json::{json, Value};
use std::{
    borrow::Cow,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, SyncSender, TrySendError},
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

pub(crate) use pet_llm::Endpoint;

/// The only allowed result of this terminal request is an Irodori direction.
/// It cannot reach the ordinary tool loop, including on malformed responses.
async fn direct_speech(cfg: &Value, out: &pet_llm::Output, trace: &mut Value, total: &mut Usage) {
    if cfg["tts_enabled"] != true || cfg["tts_preset"] != "irodori" || out.text.trim().is_empty() {
        return;
    }
    let content = out.annotated_text();
    let call = match pet_agent::emotion::generate(cfg, content.trim()).await {
        Ok(direction) => {
            total.merge(direction.usage);
            trace["llm_usage"] = json!(total);
            trace["emotion_text"] = json!(direction.text);
            json!({"id":direction.id,"name":"emotion_text",
                "arguments":json!({"emotion_text":direction.text}).to_string(),"result":direction.text})
        }
        Err(_) => {
            // An incompatible speech tool must not discard the chat reply.
            trace["emotion_text"] = json!(pet_agent::emotion::DEFAULT);
            json!({"name":"emotion_text","result":"Failed: speech direction unavailable"})
        }
    };
    if let Some(calls) = trace["tool_calls"].as_array_mut() {
        calls.push(call);
    } else {
        trace["tool_calls"] = json!([call]);
    }
}

async fn generate_reply(
    endpoint: &Endpoint,
    body: &Arc<Value>,
    tx: &SyncSender<ReplyEvent>,
    language: &str,
) -> Result<pet_llm::Output> {
    use pet_llm::Event;
    let mut stream = endpoint.start_shared(Arc::clone(body))?;
    while let Some(event) = stream.recv().await {
        match event {
            Event::Deltas(batch) => {
                for d in batch {
                    // The old signal contract exposes reasoning before content.
                    // A receiver can cancel after the first half of a delta.
                    if !d.reasoning.is_empty() {
                        emit(
                            tx,
                            ReplyEvent::Delta {
                                text: String::new(),
                                reasoning: d.reasoning,
                            },
                        )
                        .await?;
                    }
                    if !d.text.is_empty() {
                        emit(
                            tx,
                            ReplyEvent::Delta {
                                text: d.text,
                                reasoning: String::new(),
                            },
                        )
                        .await?;
                    }
                }
            }
            Event::Finished(out) => return Ok(*out),
            Event::Error(e) => return Err(e),
            Event::Http(status, "Unsupported tools") if body.get("tools").is_some() => {
                let mode = if endpoint.responses {
                    "Responses"
                } else {
                    "Chat Completions"
                };
                return Err(format!("当前模型不支持 {mode} 工具调用（HTTP {status}）"));
            }
            Event::Http(status, hint) => {
                return Err(pet_agent::http_message(language, status, hint))
            }
            _ => break,
        }
    }
    Err("模型请求已中断".into())
}
pub type Reply = (CancelToken, ReplyEvents);

/// Dropping the consumer cancels its in-flight stream, including an MCP call
/// that might otherwise wait until its deadline. A stop can race a full queue.
/// Suppress late deltas, but still deliver committed rows and side effects.
pub struct ReplyEvents {
    rx: Receiver<ReplyEvent>,
    cancel: CancelToken,
}

impl ReplyEvents {
    fn deliver(&self, event: ReplyEvent) -> Option<ReplyEvent> {
        if !self.cancel.is_cancelled() {
            return Some(event);
        }
        match event {
            ReplyEvent::Delta { .. } | ReplyEvent::Started { .. } => None,
            ReplyEvent::Error(_) | ReplyEvent::Done => Some(ReplyEvent::Cancelled),
            _ => Some(event),
        }
    }

    pub fn try_recv(&self) -> std::result::Result<ReplyEvent, mpsc::TryRecvError> {
        loop {
            if let Some(event) = self.deliver(self.rx.try_recv()?) {
                return Ok(event);
            }
        }
    }

    pub fn recv_timeout(
        &self,
        timeout: Duration,
    ) -> std::result::Result<ReplyEvent, mpsc::RecvTimeoutError> {
        let start = std::time::Instant::now();
        loop {
            let item = self
                .rx
                .recv_timeout(timeout.saturating_sub(start.elapsed()))?;
            if let Some(event) = self.deliver(item) {
                return Ok(event);
            }
        }
    }
}

impl Drop for ReplyEvents {
    fn drop(&mut self) {
        self.cancel.cancel();
    }
}
enum Input {
    Send(String, Vec<Value>),
    Retry(i64, Option<String>),
}

#[derive(Copy, Clone, PartialEq)]
pub(crate) enum Source {
    Local,
    Desktop,
    Compact,
    Companion,
}

const EVENT_CAPACITY: usize = 256;
// The desktop polls std receivers from its event loop. Only the producer
// waits on backpressure. A cancelled turn can discard a blocked delta and
// still send its terminal status, even while the model is stalled.
async fn emit(tx: &SyncSender<ReplyEvent>, mut event: ReplyEvent) -> Result<()> {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
    loop {
        match tx.try_send(event) {
            Ok(()) => return Ok(()),
            Err(TrySendError::Disconnected(_)) => return Err("聊天窗口已关闭".into()),
            Err(TrySendError::Full(pending)) => {
                if tokio::time::Instant::now() >= deadline {
                    return Err("聊天窗口长时间未响应".into());
                }
                event = pending;
                tokio::time::sleep(Duration::from_millis(8)).await;
            }
        }
    }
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
        let (tx, rx) = mpsc::sync_channel(EVENT_CAPACITY);
        let token = CancelToken::new();
        let rx = ReplyEvents {
            rx,
            cancel: token.clone(),
        };
        let Ok(permit) = self.inner.turns.clone().try_acquire_owned() else {
            let _ = tx.try_send(ReplyEvent::Error("当前对话请求过多".into()));
            return (token, rx);
        };
        let cancel = token.clone();
        let service = self.clone();
        let conv = conv.clone();
        let rt = match pet_llm::runtime() {
            Ok(rt) => rt,
            Err(e) => {
                let _ = tx.send(ReplyEvent::Error(e));
                return (token, rx);
            }
        };
        // The turn also performs synchronous storage and plugin work.
        rt.spawn_blocking(move || {
            let _permit = permit;
            rt.block_on(async {
                let terminal = tokio::select! {
                    biased;
                    _ = cancel.cancelled() => ReplyEvent::Cancelled,
                    result = service.run(&conv, input, source, &tx, &cancel) => {
                        if cancel.is_cancelled() {
                            ReplyEvent::Cancelled
                        } else {
                            result.map(|_| ReplyEvent::Done).unwrap_or_else(ReplyEvent::Error)
                        }
                    },
                };
                let _ = emit(&tx, terminal).await;
            });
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

    async fn plan_speakers(&self, cfg: &Value, conv: &Conversation) -> Result<Vec<String>> {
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
        let raw=endpoint.generate(json!([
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
        tx: &SyncSender<ReplyEvent>,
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
                match self.command(conv, text, &cfg, source, cancel)? {
                    Command::Message => {}
                    Command::Notify { text, settings } => {
                        return emit(tx, ReplyEvent::Local { text, settings }).await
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
                    settings: None,
                },
            )
            .await?;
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
            emit(tx, ReplyEvent::UserSaved(user.clone())).await?;
            user
        };
        let observation = self.attachment_summary(&cfg, &user).await?;
        let mut tail = if auto.is_some() {
            self.history(conv, None, 1)?.pop()
        } else {
            Some(user.clone())
        };
        let mut tool_cfg = Cow::Borrowed(&cfg);
        let computer =
            source == Source::Local && auto.is_none() && cfg["computer_use_enabled"] == true;
        if computer {
            // Keep desktop screenshots and observations out of third-party
            // tool calls. Discovery itself can start external MCP programs.
            tool_cfg.to_mut()["llm_mcp_enabled"] = json!(false);
        }
        if conv.is_group() {
            tool_cfg.to_mut()["llm_auto_continue_enabled"] = json!(false);
        }
        let mut tools = Tools::new(
            &tool_cfg,
            self,
            source == Source::Companion,
            endpoint.responses,
            cancel,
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
                    settings: None,
                },
            )
            .await?;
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
                self.plan_speakers(&cfg, conv)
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
                )
                .await?;
                let mut messages = self.messages(
                    &cfg,
                    conv,
                    &character,
                    source == Source::Compact,
                    user.id,
                    observation.as_deref(),
                )?;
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
                let mut body = Arc::new(body);
                let mut trace = json!({});
                let mut total = Usage::default();
                let mut calls = Vec::new();
                let mut executed: Vec<&str> = Vec::new();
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
                let mut total_calls = 0;
                let mut out = loop {
                    let result = async {
                        tools.verify_outbound(self, &tool_cfg, cancel)?;
                        generate_reply(&endpoint, &body, tx, string(&cfg["language"])).await
                    }
                    .await;
                    let mut out = result.map_err(|e| {
                        if executed.is_empty() {
                            e
                        } else {
                            format!(
                                "{e}。已执行的工具不会回滚，请勿重复执行。{}",
                                executed.join("、")
                            )
                        }
                    })?;
                    total.merge(Usage::for_round(&out.usage, &body, || usage::output(&out)));
                    trace["llm_usage"] = json!(total);
                    if out.calls.is_empty() {
                        break out;
                    }
                    if tools.empty() || source == Source::Companion {
                        return Err("该请求不允许调用工具".into());
                    }
                    tool_rounds += 1;
                    total_calls += out.calls.len();
                    if tool_rounds > max_tool_rounds || total_calls > 32 {
                        return Err("工具调用次数超过上限".into());
                    }
                    for (index, call) in out.calls.values_mut().enumerate() {
                        if call.arguments.trim().is_empty() {
                            call.arguments = "{}".to_owned();
                        }
                        if call.id.is_empty() {
                            call.id = format!("call_{}_{index}", tool_rounds - 1)
                        }
                    }
                    let body = Arc::make_mut(&mut body);
                    if endpoint.responses {
                        if out.response_id.is_empty() {
                            // Stateless Responses endpoints may omit the response ID.
                            // Replay only the calls and their outputs with matching IDs.
                            let items = body["input"].as_array_mut().ok_or("模型输入格式无效")?;
                            items.extend(out.calls.values().map(|call|json!({"type":"function_call","call_id":call.id,"name":call.name,"arguments":call.arguments})));
                        } else {
                            body["previous_response_id"] = json!(out.response_id);
                            body["input"] = json!([]);
                        }
                    } else {
                        let mut message = json!({"role":"assistant","content":out.text,"tool_calls":out.calls.values().map(|c|c.chat_json()).collect::<Vec<_>>()});
                        if !out.reasoning.is_empty()
                            && endpoint.model.to_lowercase().contains("deepseek")
                        {
                            message["reasoning_content"] = json!(out.reasoning);
                        }
                        body["messages"]
                            .as_array_mut()
                            .ok_or("模型消息格式无效")?
                            .push(message);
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
                        // Discovery and calls can block on a remote service.
                        // Recheck before a late result can enter history or a
                        // follow-up, even in a batch containing other tools.
                        if call.name.starts_with("mcp__") {
                            tools
                                .verify_outbound(self, &tool_cfg, cancel)
                                .map_err(|e| format!("{e}。MCP 操作可能已经执行，请勿重复。"))?;
                        }
                        // Only fixed categories may reach diagnostic messages.
                        // Never reflect provider-controlled names or arguments.
                        if result.is_ok() {
                            let name = match call.name.as_str() {
                                "create_alarm" => "create_alarm",
                                "start_pomodoro" => "start_pomodoro",
                                "poke_user" => "poke_user",
                                "continue_conversation" => "continue_conversation",
                                "web_search" => "web_search",
                                "web_fetch" => "web_fetch",
                                n if n.starts_with("computer_") => "computer",
                                n if n.starts_with("mcp__") => "MCP",
                                _ => "plugin",
                            };
                            if !executed.contains(&name) {
                                executed.push(name);
                            }
                        }
                        if let Some(message) = tools.poke.take() {
                            emit(
                                tx,
                                ReplyEvent::Poke {
                                    character: character.clone(),
                                    message,
                                },
                            )
                            .await?;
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
                                    settings: Some(settings),
                                },
                            )
                            .await?;
                        }
                        if call.name.starts_with("computer_") {
                            // The keyboard/clipboard payload, observations and
                            // raw images are request-local, never chat history.
                            calls.push(json!({"name":call.name}));
                        } else {
                            calls.push(json!({"name":call.name,"arguments":call.arguments,"result":content}));
                        }
                        if split {
                            let sources = crate::web::sources(
                                &mut out.text,
                                &mut tools.sources,
                                &mut out.sources,
                            );
                            if !sources.is_empty() {
                                trace["web_search_sources"] = json!(sources);
                            }
                            trace["tool_calls"] = Value::Array(std::mem::take(&mut calls));
                            if !out.actions.is_empty() {
                                trace["actions"] = json!(out.actions)
                            }
                            direct_speech(&cfg, &out, &mut trace, &mut total).await;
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
                            emit(tx, ReplyEvent::AssistantSaved(msg)).await?;
                            emit(
                                tx,
                                ReplyEvent::Started {
                                    character: character.clone(),
                                },
                            )
                            .await?;
                            trace = json!({});
                            total = Usage::default();
                            out.text.clear();
                        }
                        if endpoint.responses {
                            body["input"].as_array_mut().ok_or("模型输入格式无效")?.push(json!({"type":"function_call_output","call_id":call.id,"output":content}));
                        } else {
                            body["messages"]
                                .as_array_mut()
                                .ok_or("模型消息格式无效")?
                                .push(
                                    json!({"role":"tool","tool_call_id":call.id,"content":content}),
                                );
                        }
                    }
                    tools.append_observation(body, endpoint.responses);
                    tools.apply(body, endpoint.responses);
                };
                if cancel.is_cancelled() {
                    return Ok(());
                }
                if !calls.is_empty() {
                    trace["tool_calls"] = Value::Array(calls);
                }
                let sources =
                    crate::web::sources(&mut out.text, &mut tools.sources, &mut out.sources);
                if !sources.is_empty() {
                    trace["web_search_sources"] = json!(sources)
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
                            out.strip_speaker_prefix(&prefix);
                        }
                    }
                }
                direct_speech(&cfg, &out, &mut trace, &mut total).await;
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
                emit(tx, ReplyEvent::AssistantSaved(msg)).await?;
            }
        }
        if auto.is_some() {
            emit(
                tx,
                ReplyEvent::Local {
                    text: "自动聊天已达到最大轮次 (30)，已自动停止。".into(),
                    settings: None,
                },
            )
            .await?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod channel_tests {
    use super::*;

    #[test]
    fn cancel_after_reasoning_hides_same_frame_content_and_late_errors() {
        let (tx, rx) = mpsc::sync_channel(EVENT_CAPACITY);
        let cancel = CancelToken::new();
        let output = ReplyEvents {
            rx,
            cancel: cancel.clone(),
        };
        for (text, reasoning) in [("", "first"), ("hidden", ""), ("late", "")] {
            tx.send(ReplyEvent::Delta {
                text: text.into(),
                reasoning: reasoning.into(),
            })
            .unwrap();
        }
        tx.send(ReplyEvent::Error("late provider failure".into()))
            .unwrap();
        assert!(
            matches!(output.try_recv(),Ok(ReplyEvent::Delta{reasoning,..}) if reasoning=="first")
        );
        cancel.cancel();
        assert!(matches!(output.try_recv(), Ok(ReplyEvent::Cancelled)));
        assert!(matches!(output.try_recv(), Err(mpsc::TryRecvError::Empty)));
    }

    #[tokio::test]
    async fn bounded_delta_queue_backpressure_is_interruptible() {
        let (tx, rx) = mpsc::sync_channel(EVENT_CAPACITY);
        let cancel = CancelToken::new();
        let output = ReplyEvents {
            rx,
            cancel: cancel.clone(),
        };
        for _ in 0..EVENT_CAPACITY {
            tx.try_send(ReplyEvent::Delta {
                text: "stream".into(),
                reasoning: String::new(),
            })
            .unwrap();
        }
        assert!(matches!(
            tx.try_send(ReplyEvent::Done),
            Err(TrySendError::Full(_))
        ));
        let pending = emit(&tx, ReplyEvent::Done);
        tokio::pin!(pending);
        assert!(
            tokio::time::timeout(Duration::from_millis(20), &mut pending)
                .await
                .is_err()
        );
        drop(output);
        assert!(cancel.is_cancelled());
        assert!(tokio::time::timeout(Duration::from_secs(1), pending)
            .await
            .unwrap()
            .is_err());
    }
}
