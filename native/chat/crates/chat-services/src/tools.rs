//! Bind tools to one model request. Only an explicitly approved server may
//! execute a call, and its settings must still match the discovery snapshot.
use crate::{config::string, ChatService, Result};
use pet_llm::Call;
use reqwest::Client;
use serde_json::{json, Value};
use std::{collections::HashMap, path::Path, sync::Arc, time::Duration};
use tokio::time::timeout;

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
        static SLOTS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
        let slot = SLOTS.try_acquire().map_err(|_| "插件调用繁忙")?;
        let (tx, rx) = tokio::sync::oneshot::channel();
        let invoke = self.invoke.clone();
        std::thread::Builder::new()
            .name("chat-plugin".into())
            .spawn(move || {
                // Keep the slot until the synchronous host request returns,
                // even if the caller times out or cancels this turn.
                let _slot = slot;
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

struct Server {
    cfg: Value,
    transport: pet_mcp::Client,
}

fn preapproved(server: &Value) -> bool {
    server.get("enabled").is_none_or(|v| v == true) && server["require_approval"] == "never"
}

fn approved(cfg: &Value) -> bool {
    preapproved(cfg) && matches!(string(&cfg["transport"]), "http" | "stdio")
}

fn allowed(cfg: &Value, name: &str) -> bool {
    pet_mcp::tool_scope(cfg.get("allowed_tools"))
        .is_some_and(|scope| scope.is_empty() || scope.contains(&name))
}

fn registered(settings: &Value, server: &Value) -> bool {
    settings["llm_mcp_enabled"] == true
        && settings["llm_mcp_servers"]
            .as_array()
            .is_some_and(|servers| servers.contains(server))
}

fn native_enabled(cfg: &Value) -> bool {
    cfg.get("llm_mcp_use_native").is_none_or(|v| v == true)
}

/// Only migrate the two application scripts after normal approval checks.
/// Never replace tools based on their basename alone. Third-party servers
/// and wrappers with custom flags retain their authorized command verbatim.
fn resolve_bundled(config: &mut pet_mcp::Config, assets: &Path, bin: &Path) -> Result<()> {
    if config.transport != "stdio" {
        return Ok(());
    }
    let Some(script) = config.args.first() else {
        return Ok(());
    };
    let Some(name) = pet_mcp::bundled_server(
        &config.command,
        Path::new(script),
        Path::new(&config.cwd),
        assets,
    ) else {
        return Ok(());
    };
    let exe = bin.join(format!("{name}{}", std::env::consts::EXE_SUFFIX));
    if !exe.is_file() || exe.is_symlink() {
        return Err(format!("缺少原生 MCP 服务 {name}"));
    }
    config.command = exe.to_str().ok_or("MCP 服务路径无效")?.to_owned();
    if config.cwd.is_empty() {
        config.cwd = assets.to_str().ok_or("MCP 服务路径无效")?.to_owned();
    }
    config.args.remove(0);
    Ok(())
}

#[cfg(test)]
mod bundled_tests {
    use super::*;
    #[test]
    fn only_migrate_the_application_script_and_preserve_authorized_arguments() {
        let root = tempfile::tempdir().unwrap();
        let external = tempfile::tempdir().unwrap();
        let command = "python3";
        let mut cfg = pet_mcp::Config {
            transport: "stdio".into(),
            command: command.into(),
            cwd: external.path().to_str().unwrap().into(),
            args: vec!["filesystem_mcp_server.py".into(), "授权目录".into()],
            ..Default::default()
        };
        resolve_bundled(&mut cfg, root.path(), root.path()).unwrap();
        assert_eq!(cfg.command, command);
        cfg.cwd = root.path().to_str().unwrap().into();
        assert!(resolve_bundled(&mut cfg, root.path(), root.path()).is_err());
        let program = root.path().join(format!(
            "filesystem-mcp-server{}",
            std::env::consts::EXE_SUFFIX
        ));
        std::fs::write(&program, b"fixture").unwrap();
        resolve_bundled(&mut cfg, root.path(), root.path()).unwrap();
        assert_eq!(Path::new(&cfg.command), program);
        assert_eq!(cfg.args, ["授权目录"]);
    }
}

impl Server {
    fn open(cfg: &Value, assets: &Path) -> Result<Self> {
        if !approved(cfg) {
            return Err("未授权使用该 MCP 服务".into());
        }
        let mut config: pet_mcp::Config =
            serde_json::from_value(cfg.clone()).map_err(|_| "无效的 MCP 配置")?;
        if let Some(bin) = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(Path::to_path_buf))
        {
            resolve_bundled(&mut config, assets, &bin)?;
        }
        config.timeout_seconds = Some(config.timeout_seconds.unwrap_or(30).clamp(3, 120));
        // Preserve the scope of the discovery snapshot. The transport lives
        // until the end of this turn and uses the host's existing Tokio runtime.
        Ok(Self {
            cfg: cfg.clone(),
            transport: pet_mcp::Client::new(config),
        })
    }

    async fn request(&self, method: &'static str, params: Value) -> Result<Value> {
        self.transport
            .request(method, params, &pet_mcp::CancellationToken::new())
            .await
            .map_err(|e| match e {
                pet_mcp::Error::Timeout(_) => "MCP 请求超时".into(),
                pet_mcp::Error::Rpc(_) => "MCP 服务拒绝了请求".into(),
                _ => "MCP 请求失败".into(),
            })
    }
}

#[derive(Default)]
pub(crate) struct Tools {
    specs: Vec<Value>,
    // Index in the turn's immutable settings, plus the provider descriptor.
    // Revalidate against current approvals before every outbound round.
    native: Vec<(usize, Value)>,
    pub warnings: Vec<String>,
    servers: Vec<Server>,
    names: HashMap<String, (usize, String)>,
    plugin_ids: HashMap<String, String>,
    pub sources: Vec<Value>,
    pub changes: Option<crate::SavedSetting>,
    pub poke: Option<String>,
    computer: Option<crate::computer::Session>,
    remaining: u64,
}

impl Tools {
    /// Token estimates only inspect static schemas. A local command must
    /// never start an MCP program or send discovery traffic.
    pub(crate) fn builtins(cfg: &Value) -> Self {
        let mut tools = Self::default();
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
        tools
    }

    pub async fn new(
        cfg: &Value,
        svc: &ChatService,
        remote: bool,
        responses: bool,
        cancel: &crate::CancelToken,
    ) -> Result<Self> {
        if remote {
            return Ok(Self::default());
        }
        let mut tools = Self::builtins(cfg);
        if cfg["llm_mcp_enabled"] != true {
            return Ok(tools);
        }
        let allow_native = responses && native_enabled(cfg);
        for (index, cfg) in cfg["llm_mcp_servers"]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
            .filter(|(_, s)| preapproved(s))
        {
            if cancel.is_cancelled() {
                return Err("工具发现已取消".into());
            }
            let Some(scope) = pet_mcp::tool_scope(cfg.get("allowed_tools")) else {
                tools
                    .warnings
                    .push("MCP 工具允许列表无效，已跳过该服务".into());
                continue;
            };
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
                    let url = cfg["url"].as_str().unwrap_or_default();
                    if pet_mcp::http::endpoint(url).is_err() {
                        tools
                            .warnings
                            .push("MCP 服务地址无效，已跳过该连接器".into());
                        continue;
                    }
                    item["server_url"] = json!(url.trim());
                }
                if !string(&cfg["description"]).is_empty() {
                    item["server_description"] = cfg["description"].clone();
                }
                if !string(&cfg["authorization"]).is_empty() {
                    item["authorization"] = cfg["authorization"].clone();
                }
                if !scope.is_empty() {
                    item["allowed_tools"] = json!(scope);
                }
                tools.native.push((index, item));
                continue;
            }
            // Earlier discovery can have awaited a slow server. Never launch
            // a second command from an approval revoked during that wait.
            if !registered(&svc.settings()?, cfg) || cancel.is_cancelled() {
                return Err("MCP 服务授权已更改或已取消".into());
            }
            let Ok(server) = Server::open(cfg, &svc.inner.assets) else {
                tools.warnings.push(format!(
                    "MCP 服务 {} 未能启动，已跳过",
                    string(&cfg["label"])
                ));
                continue;
            };
            let Ok(list) = server.request("tools/list", json!({})).await else {
                tools.warnings.push(format!(
                    "MCP 服务 {} 工具发现失败，已跳过",
                    string(&cfg["label"])
                ));
                continue;
            };
            let before = tools.names.len();
            for item in list["tools"].as_array().into_iter().flatten() {
                let name = string(&item["name"]);
                if name.is_empty() || (!scope.is_empty() && !scope.contains(&name)) {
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
            if tools.names.len() != before {
                tools.servers.push(server);
            }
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
    pub fn verify_outbound(
        &self,
        svc: &ChatService,
        original: &Value,
        cancel: &crate::CancelToken,
    ) -> Result<()> {
        if !self.native.is_empty() || !self.servers.is_empty() {
            let current = svc.settings()?;
            if (!self.native.is_empty() && !native_enabled(&current))
                || ["llm_api_url", "llm_api_key", "llm_api_mode", "llm_model_id"]
                    .iter()
                    .any(|key| current[*key] != original[*key])
                || self
                    .servers
                    .iter()
                    .any(|server| !registered(&current, &server.cfg))
                || self
                    .native
                    .iter()
                    .any(|(index, _)| !registered(&current, &original["llm_mcp_servers"][*index]))
            {
                return Err("MCP 服务或模型授权已更改，已停止请求".into());
            }
        }
        if let Some(session) = &self.computer {
            session.verify_observations(svc, cancel)?;
        }
        if cancel.is_cancelled() {
            return Err("工具请求已取消".into());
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
            specs.extend(self.native.iter().map(|(_, descriptor)| descriptor.clone()));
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
        if cancel.is_cancelled() {
            return Err("工具调用已取消".into());
        }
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
        if !registered(&cfg, &srv.cfg) || !approved(&srv.cfg) || !allowed(&srv.cfg, name) {
            return Err("工具授权已更改".into());
        }
        let result = srv
            .request("tools/call", json!({"name":name,"arguments":args}))
            .await?;
        mcp_result_text(&result)
    }
}

fn mcp_result_text(result: &Value) -> Result<String> {
    let mut text = String::new();
    let mut add = |value: &str| -> Result<()> {
        if !value.is_empty() {
            if text.len().saturating_add(value.len()) >= MAX_RESPONSE {
                return Err("MCP 响应过长".into());
            }
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str(value);
        }
        Ok(())
    };
    for part in result["content"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|p| p.is_object())
    {
        match part["type"].as_str() {
            Some("image") => add("[MCP image output omitted]")?,
            Some("text") => add(part["text"].as_str().unwrap_or(""))?,
            _ if part.get("text").is_some() => add(string(&part["text"]))?,
            _ => add(&part.to_string())?,
        }
    }
    if !result["structuredContent"].is_null() {
        add(&result["structuredContent"].to_string())?;
    }
    if text.is_empty() {
        text = result.to_string();
        if text.len() > MAX_RESPONSE {
            return Err("MCP 响应过长".into());
        }
    }
    if result["isError"] == true {
        text.insert_str(0, "MCP tool returned an error: ");
    }
    Ok(text)
}

#[test]
fn mcp_images_omit_binary_payloads_but_keep_text_and_structured_errors() {
    let response = json!({"content":[{"type":"image","data":"private image"},{"type":"text","text":"🌸"}],"structuredContent":{"猫":true}});
    let text = mcp_result_text(&response).unwrap();
    assert_eq!(text, "[MCP image output omitted]\n🌸\n{\"猫\":true}");
    let err =
        mcp_result_text(&json!({"isError":true,"content":[{"type":"text","text":"bad input"}]}))
            .unwrap();
    assert_eq!(err, "MCP tool returned an error: bad input");
}
