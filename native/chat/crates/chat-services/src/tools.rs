//! Bind tools to one model request. Only an explicitly approved server may
//! execute a call, and its settings must still match the discovery snapshot.
use crate::{config::string, model::network_error, ChatService, Result};
use pet_llm::Call;
use reqwest::Client;
use serde_json::{json, Value};
use std::{collections::HashMap, process::Stdio, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    time::timeout,
};

const VERSION: &str = "2025-06-18";
const MAX_RESPONSE: usize = 8 * 1024 * 1024;

type PluginInvoker = dyn Fn(&str, Value) -> Result<Value> + Send + Sync;

pub(crate) struct PluginTools {
    specs: Vec<Value>,
    invoke: Arc<PluginInvoker>,
}

impl ChatService {
    /// Attach a host-owned snapshot to one desktop service handle. This
    /// leaves all previous handles and already running requests unchanged.
    pub fn with_plugin_tools(&self, specs: Vec<Value>, invoke: Arc<PluginInvoker>) -> Self {
        Self {
            inner: self.inner.clone(),
            plugins: Some(Arc::new(PluginTools { specs, invoke })),
        }
    }
}

impl PluginTools {
    async fn call(&self, id: String, args: Value) -> Result<String> {
        // The host bridge is synchronous. Run it outside the request runtime
        // so cancelling a stalled plugin does not wait for its IPC timeout.
        let (tx, rx) = tokio::sync::oneshot::channel();
        let invoke = self.invoke.clone();
        std::thread::Builder::new()
            .name("chat-plugin".into())
            .spawn(move || {
                if !tx.is_closed() {
                    let _ = tx.send(invoke(&id, args));
                }
            })
            .map_err(|_| "无法启动插件调用")?;
        let value = timeout(Duration::from_secs(11), rx)
            .await
            .map_err(|_| "插件调用超时")?
            .map_err(|_| "插件调用中断")??;
        let text = match value {
            Value::Null => String::new(),
            Value::String(text) => text,
            value => value.to_string(),
        };
        if text.len() > MAX_RESPONSE {
            return Err("插件响应过长".into());
        }
        Ok(text)
    }
}

struct StdioServer {
    _process: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

struct Server {
    cfg: Value,
    session: String,
    protocol: String,
    child: Option<StdioServer>,
    seq: u64,
}

fn approved(cfg: &Value) -> bool {
    cfg["enabled"] != false
        && cfg["require_approval"] == "never"
        && matches!(string(&cfg["transport"]), "http" | "stdio")
}

fn allowed(cfg: &Value, name: &str) -> bool {
    match &cfg["allowed_tools"] {
        Value::Array(values) => values.is_empty() || values.iter().any(|v| v == name),
        Value::String(s) => s.trim().is_empty() || s.split(',').any(|s| s.trim() == name),
        Value::Null => true,
        _ => false,
    }
}

impl Server {
    fn open(cfg: &Value) -> Result<Self> {
        if !approved(cfg) {
            return Err("未授权使用该 MCP 服务".into());
        }
        let child = if cfg["transport"] == "stdio" {
            let command = string(&cfg["command"]);
            if command.is_empty() {
                return Err("MCP 服务启动命令为空".into());
            }
            let mut cmd = Command::new(command);
            if let Some(args) = cfg["args"].as_array() {
                cmd.args(args.iter().filter_map(Value::as_str));
            }
            if let Some(env) = cfg["env"].as_object() {
                for (name, val) in env {
                    if let Some(s) = val.as_str() {
                        cmd.env(name, s);
                    }
                }
            }
            if !string(&cfg["cwd"]).is_empty() {
                cmd.current_dir(string(&cfg["cwd"]));
            }
            #[cfg(windows)]
            cmd.creation_flags(0x08000000);
            let mut process = cmd
                .kill_on_drop(true)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| e.to_string())?;
            let input = process.stdin.take().ok_or("无法打开 MCP 输入流")?;
            let output = BufReader::new(process.stdout.take().ok_or("无法打开 MCP 输出流")?);
            Some(StdioServer {
                _process: process,
                input,
                output,
            })
        } else {
            None
        };
        Ok(Self {
            child,
            cfg: cfg.clone(),
            session: String::new(),
            protocol: VERSION.into(),
            seq: 0,
        })
    }

    async fn request(&mut self, client: &Client, method: &str, params: Value) -> Result<Value> {
        let secs = self.cfg["timeout_seconds"]
            .as_u64()
            .unwrap_or(30)
            .clamp(3, 120);
        timeout(
            Duration::from_secs(secs),
            self.request_inner(client, method, params),
        )
        .await
        .map_err(|_| "MCP 请求超时")?
    }

    async fn request_inner(
        &mut self,
        client: &Client,
        method: &str,
        params: Value,
    ) -> Result<Value> {
        let notify = method.starts_with("notifications/");
        self.seq += 1;
        let mut body = json!({"jsonrpc":"2.0","method":method,"params":params});
        if !notify {
            body["id"] = json!(self.seq)
        }
        if let Some(child) = &mut self.child {
            child
                .input
                .write_all(format!("{body}\n").as_bytes())
                .await
                .map_err(|e| e.to_string())?;
            if notify {
                return Ok(Value::Null);
            }
            let mut line = Vec::new();
            loop {
                let buf = child.output.fill_buf().await.map_err(|e| e.to_string())?;
                if buf.is_empty() {
                    return Err("MCP 进程已退出".into());
                }
                let end = buf.iter().position(|&b| b == b'\n');
                let n = end.unwrap_or(buf.len());
                if line.len() + n > MAX_RESPONSE {
                    return Err("MCP 响应过长".into());
                }
                line.extend_from_slice(&buf[..n]);
                child.output.consume(n + usize::from(end.is_some()));
                if end.is_some() {
                    let value =
                        serde_json::from_slice::<Value>(&line).map_err(|_| "无效的 MCP 响应")?;
                    if value["id"] == self.seq {
                        return mcp_result(value);
                    }
                    line.clear();
                }
            }
        }
        let mut request = client
            .post(string(&self.cfg["url"]))
            .header("Accept", "application/json, text/event-stream")
            .header("MCP-Protocol-Version", &self.protocol)
            .json(&body);
        let auth = string(&self.cfg["authorization"]);
        if !auth.is_empty() {
            request = if auth.to_ascii_lowercase().starts_with("bearer ") {
                request.header("Authorization", auth)
            } else {
                request.bearer_auth(auth)
            };
        }
        if !self.session.is_empty() {
            request = request.header("Mcp-Session-Id", &self.session)
        }
        let mut r = request
            .send()
            .await
            .and_then(|r| r.error_for_status())
            .map_err(network_error)?;
        if let Some(s) = r
            .headers()
            .get("Mcp-Session-Id")
            .and_then(|v| v.to_str().ok())
        {
            self.session = s.into()
        }
        if notify {
            return Ok(Value::Null);
        }
        let mut data = Vec::new();
        while let Some(chunk) = r.chunk().await.map_err(network_error)? {
            if data.len() + chunk.len() > MAX_RESPONSE {
                return Err("MCP 响应过长".into());
            }
            data.extend_from_slice(&chunk);
            if let Ok(value) = serde_json::from_slice::<Value>(&data) {
                if value["id"] == self.seq {
                    return mcp_result(value);
                }
            }
            if let Ok(text) = std::str::from_utf8(&data) {
                for line in text.lines().filter_map(|s| s.strip_prefix("data:")) {
                    if let Ok(value) = serde_json::from_str::<Value>(line) {
                        if value["id"] == self.seq {
                            return mcp_result(value);
                        }
                    }
                }
            }
        }
        Err("未收到匹配的 MCP 响应".into())
    }

    async fn list(&mut self, client: &Client) -> Result<Value> {
        let init=self.request(client,"initialize",json!({"protocolVersion":VERSION,"capabilities":{},"clientInfo":{"name":"bandori-pet","version":env!("CARGO_PKG_VERSION")}})).await?;
        if let Some(v) = init["protocolVersion"].as_str() {
            self.protocol = v.into()
        }
        self.request(client, "notifications/initialized", json!({}))
            .await?;
        self.request(client, "tools/list", json!({})).await
    }
}

fn mcp_result(value: Value) -> Result<Value> {
    if !value["error"].is_null() {
        return Err(format!("MCP: {}", string(&value["error"]["message"])));
    }
    Ok(value["result"].clone())
}

#[derive(Default)]
pub(crate) struct Tools {
    specs: Vec<Value>,
    native: Vec<Value>,
    pub warnings: Vec<String>,
    servers: Vec<Server>,
    names: HashMap<String, (usize, String)>,
    plugin_ids: HashMap<String, String>,
    pub sources: Vec<Value>,
    pub changes: Option<Value>,
    pub poke: Option<String>,
    computer: Option<crate::computer::Session>,
    remaining: u64,
}

impl Tools {
    pub async fn new(cfg: &Value, client: &Client, remote: bool, responses: bool) -> Result<Self> {
        let mut tools = Self::default();
        if remote {
            return Ok(tools);
        }
        if cfg["llm_web_search_enabled"] == true {
            tools.specs.push(json!({"name":"web_search","description":"Search the public web only when the user needs current or external information.","parameters":{"type":"object","properties":{"query":{"type":"string"},"max_results":{"type":"integer"}},"required":["query"]}}))
        }
        if cfg["llm_web_fetch_enabled"] == true {
            tools.specs.push(json!({"name":"web_fetch","description":"Read a public HTTP or HTTPS page as untrusted text.","parameters":{"type":"object","properties":{"url":{"type":"string"},"max_chars":{"type":"integer"}},"required":["url"]}}))
        }
        if cfg["llm_auto_continue_enabled"] == true {
            tools.remaining = cfg["llm_auto_continue_max_turns"]
                .as_u64()
                .unwrap_or(5)
                .clamp(1, 20)
                - 1;
            tools.specs.push(json!({"name":"continue_conversation","description":"Continue speaking as the same character only when another remark is needed.","parameters":{"type":"object","properties":{}}}))
        }
        tools.specs.push(json!({"name":"create_alarm","description":"Create a local alarm only at the user's request. Time uses HH:MM, date is YYYY-MM-DD, Monday is day 0.","parameters":{"type":"object","properties":{"time":{"type":"string"},"date":{"type":"string"},"description":{"type":"string"},"character":{"type":"string"},"repeat_days":{"type":"array","items":{"type":"integer"}}},"required":["time"]}}));
        tools.specs.push(json!({"name":"start_pomodoro","description":"Start a 25-minute Pomodoro timer only at the user's request.","parameters":{"type":"object","properties":{"repeat_count":{"type":"integer"},"description":{"type":"string"},"character":{"type":"string"}}}}));
        tools.specs.push(json!({"name":"poke_user","description":"Playfully nudge the user, for instance when returning a poke.","parameters":{"type":"object","properties":{"message":{"type":"string","description":"An optional short line for the poke."}}}}));
        if cfg["llm_mcp_enabled"] != true {
            return Ok(tools);
        }
        let allow_native = responses && cfg["llm_mcp_use_native"] != false;
        for cfg in cfg["llm_mcp_servers"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|s| s["enabled"] != false && s["require_approval"] == "never")
        {
            // Keep HTTP authorization local by default. Only an explicitly
            // native connector delegates its credential to the Responses API.
            if cfg["transport"] == "native" {
                let label = string(&cfg["label"]);
                if !allow_native
                    || (string(&cfg["connector_id"]).is_empty() && string(&cfg["url"]).is_empty())
                {
                    tools
                        .warnings
                        .push(format!("MCP 服务 {label} 需要启用 Responses 原生连接器"));
                    continue;
                }
                let mut item =
                    json!({"type":"mcp","server_label":label,"require_approval":"never"});
                if !string(&cfg["connector_id"]).is_empty() {
                    item["connector_id"] = cfg["connector_id"].clone();
                } else {
                    item["server_url"] = cfg["url"].clone();
                }
                if !string(&cfg["description"]).is_empty() {
                    item["server_description"] = cfg["description"].clone();
                }
                if !string(&cfg["authorization"]).is_empty() {
                    item["authorization"] = cfg["authorization"].clone();
                }
                let allowed: Vec<&str> = match &cfg["allowed_tools"] {
                    Value::Array(rows) => rows.iter().filter_map(Value::as_str).collect(),
                    Value::String(names) => names
                        .split(',')
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .collect(),
                    Value::Null => vec![],
                    _ => continue,
                };
                if !allowed.is_empty() {
                    item["allowed_tools"] = json!(allowed);
                }
                tools.native.push(item);
                continue;
            }
            let Ok(mut server) = Server::open(cfg) else {
                tools.warnings.push(format!(
                    "MCP 服务 {} 未能启动，已跳过",
                    string(&cfg["label"])
                ));
                continue;
            };
            let Ok(list) = server.list(client).await else {
                tools.warnings.push(format!(
                    "MCP 服务 {} 工具发现失败，已跳过",
                    string(&cfg["label"])
                ));
                continue;
            };
            for item in list["tools"].as_array().into_iter().flatten() {
                let name = string(&item["name"]);
                if name.is_empty() || !allowed(cfg, name) {
                    continue;
                }
                let clean = |s: &str| {
                    s.chars()
                        .map(|c| {
                            if c.is_ascii_alphanumeric() || c == '-' {
                                c
                            } else {
                                '_'
                            }
                        })
                        .collect::<String>()
                };
                let key = format!("mcp__{}__{}", clean(string(&cfg["label"])), clean(name))
                    .chars()
                    .take(64)
                    .collect::<String>();
                if tools.names.contains_key(&key) {
                    return Err(format!("MCP 工具名称冲突：{key}"));
                }
                let schema = if item["inputSchema"].is_object() {
                    item["inputSchema"].clone()
                } else {
                    json!({"type":"object","properties":{}})
                };
                tools
                    .names
                    .insert(key.clone(), (tools.servers.len(), name.to_owned()));
                tools.specs.push(json!({"name":key,"description":string(&item["description"]),"parameters":schema}));
            }
            tools.servers.push(server);
        }
        Ok(tools)
    }
    pub fn bind_desktop_plugins(&mut self, svc: &ChatService) {
        let Some(plugins) = &svc.plugins else { return };
        for item in &plugins.specs {
            let spec = &item["spec"];
            let name = string(&spec["name"]);
            let Some(id) = item["id"].as_str().filter(|s| !s.trim().is_empty()) else {
                continue;
            };
            if !(1..=64).contains(&name.len())
                || !name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
                || matches!(
                    name,
                    "web_search"
                        | "web_fetch"
                        | "continue_conversation"
                        | "create_alarm"
                        | "start_pomodoro"
                        | "poke_user"
                )
                || name.starts_with("mcp__")
                || name.starts_with("computer_")
                || self.specs.iter().any(|prior| prior["name"] == name)
            {
                continue;
            }
            let schema = if spec["parameters"].is_object() {
                spec["parameters"].clone()
            } else {
                json!({"type":"object","properties":{}})
            };
            self.plugin_ids.insert(name.to_string(), id.to_string());
            self.specs.push(
                json!({"name":name,"description":string(&spec["description"]),"parameters":schema}),
            );
        }
    }
    pub fn bind_computer(&mut self, cfg: &Value) {
        self.specs.extend(crate::computer::specs(cfg));
        self.computer = Some(crate::computer::Session::new(cfg));
    }
    pub fn verify_observations(
        &self,
        svc: &ChatService,
        cancel: &crate::CancelToken,
    ) -> Result<()> {
        if let Some(session) = &self.computer {
            session.verify_observations(svc, cancel)?;
        }
        Ok(())
    }
    pub fn append_observation(&mut self, body: &mut Value, responses: bool) {
        if let Some(computer) = &mut self.computer {
            computer.append_observation(body, responses)
        }
    }
    pub fn empty(&self) -> bool {
        self.specs.is_empty()
    }
    pub fn apply(&self, body: &mut Value, responses: bool) {
        let mut specs = self
            .specs
            .iter()
            .filter(|s| self.remaining > 0 || s["name"] != "continue_conversation")
            .map(|s| {
                if responses {
                    let mut item = s.clone();
                    item["type"] = json!("function");
                    item
                } else {
                    json!({"type":"function","function":s})
                }
            })
            .collect::<Vec<_>>();
        if responses {
            specs.extend(self.native.iter().cloned());
        }
        if !specs.is_empty() {
            body["tools"] = Value::Array(specs);
            body["tool_choice"] = json!("auto");
        }
    }

    pub async fn execute(
        &mut self,
        svc: &ChatService,
        client: &Client,
        call: &Call,
        cancel: &crate::CancelToken,
    ) -> Result<String> {
        let args: Value =
            serde_json::from_str(&call.arguments).map_err(|_| "工具参数不是合法 JSON")?;
        if !args.is_object() {
            return Err("工具参数必须为对象".into());
        }
        let cfg = svc.settings()?;
        if !self.specs.iter().any(|s| s["name"] == call.name) {
            return Err("当前请求无权使用该工具".into());
        }
        // A single turn may inspect the desktop or use the public web,
        // never both. Removing the opposite family from specs blocks even
        // calls batched into the same response and future tool rounds.
        if call.name.starts_with("computer_") {
            let computer = self.computer.as_mut().ok_or("当前请求未获电脑操作权限")?;
            self.specs
                .retain(|s| !matches!(string(&s["name"]), "web_search" | "web_fetch"));
            return computer.run(svc, client, &call.name, &args, cancel).await;
        }
        if matches!(call.name.as_str(), "web_search" | "web_fetch") && self.computer.is_some() {
            self.computer = None;
            self.specs
                .retain(|s| !string(&s["name"]).starts_with("computer_"));
        }
        match call.name.as_str() {
            "web_search" if cfg["llm_web_search_enabled"] == true => {
                let hits = crate::web::search(&cfg, &args).await?;
                let summary = Value::Array(hits.clone()).to_string();
                self.sources.extend(hits);
                return Ok(summary);
            }
            "web_fetch" if cfg["llm_web_fetch_enabled"] == true => {
                return crate::web::fetch(&args).await
            }
            "poke_user" => {
                self.poke = Some(string(&args["message"]).chars().take(240).collect());
                return Ok("已戳了戳用户。请用角色口吻自然承接，不要提到工具调用细节。".into());
            }
            "create_alarm" | "start_pomodoro" => {
                let (message, patch) = svc.reminder(&call.name, &args)?;
                self.changes = Some(patch);
                return Ok(message);
            }
            "continue_conversation"
                if cfg["llm_auto_continue_enabled"] == true && self.remaining > 0 =>
            {
                self.remaining -= 1;
                return Ok(format!(
                    "可以继续以当前角色口吻补充下一句，剩余 {} 次。",
                    self.remaining
                ));
            }
            _ => {}
        }
        if let Some(id) = self.plugin_ids.get(&call.name) {
            return svc
                .plugins
                .as_ref()
                .ok_or("插件不可用")?
                .call(id.clone(), args)
                .await;
        }
        let (index, name) = self.names.get(&call.name).ok_or("未授权使用该工具")?;
        let srv = &mut self.servers[*index];
        if cfg["llm_mcp_enabled"] != true
            || !cfg["llm_mcp_servers"]
                .as_array()
                .is_some_and(|servers| servers.contains(&srv.cfg))
            || !approved(&srv.cfg)
            || !allowed(&srv.cfg, name)
        {
            return Err("工具授权已更改".into());
        }
        let result = srv
            .request(client, "tools/call", json!({"name":name,"arguments":args}))
            .await?;
        let text = result["content"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|part| part["text"].as_str())
            .collect::<Vec<_>>()
            .join("\n");
        if text.is_empty() {
            return Ok(result.to_string());
        }
        Ok(text)
    }
}
