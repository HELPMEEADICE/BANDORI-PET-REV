//! Only the in-process runtime may use these commands. The parent pipe never
//! receives credentials or a callable plugin handle. Tool IDs are checked
//! against a single, current registration generation both before and after use.
use crate::{
    error::{denied, method_unknown, object, required},
    supervisor::Supervisor,
    Error, Result,
};
use pet_plugin_core::permission_allowed;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

fn valid_name(name: &str) -> bool {
    (1..=64).contains(&name.len())
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
        && !name.starts_with("mcp__")
        && !name.starts_with("computer_")
        && !matches!(
            name,
            "web_search"
                | "web_fetch"
                | "continue_conversation"
                | "create_alarm"
                | "start_pomodoro"
                | "poke_user"
        )
}

fn tools(registrations: &[Value], allowed: impl Fn(&str) -> bool) -> Vec<Value> {
    let mut counts = HashMap::new();
    let mut seen = HashSet::new();
    for item in registrations {
        if let Some(id) = item["id"].as_str() {
            *counts.entry(id).or_insert(0usize) += 1;
        }
    }
    registrations
        .iter()
        .filter_map(|item| {
            let id = item["id"].as_str()?;
            let owner = item["plugin_id"].as_str()?;
            let spec = &item["spec"];
            let name = spec["name"].as_str()?.trim();
            if id.is_empty()
                || counts.get(id) != Some(&1)
                || !allowed(owner)
                || !valid_name(name)
                || !seen.insert(name)
            {
                return None;
            }
            let schema = if spec["parameters"].is_object() {
                spec["parameters"].clone()
            } else {
                json!({"type":"object","properties":{}})
            };
            Some(json!({"id":id,"plugin_id":owner,"spec":{"name":name,
            "description":spec["description"].as_str().unwrap_or_default(),"parameters":schema}}))
        })
        .collect()
}

fn command_args<'a>(text: &'a str, spec: &Value) -> Option<&'a str> {
    let matches = |trigger: &str| {
        if trigger.is_empty() {
            return None;
        }
        let tail = text.strip_prefix(trigger)?;
        (tail.is_empty() || tail.starts_with(' ')).then(|| tail.trim())
    };
    let triggers = &spec["triggers"];
    triggers
        .as_str()
        .and_then(matches)
        .or_else(|| {
            triggers
                .as_array()?
                .iter()
                .filter_map(Value::as_str)
                .find_map(matches)
        })
        .or_else(|| {
            let name = spec["name"].as_str()?.trim();
            if name.is_empty() {
                return None;
            }
            matches(&format!("/{name}"))
        })
}

fn sanitize_message(original: &Value, patch: &Value) -> Value {
    let mut payload = original.clone();
    if let Some(fields) = payload.as_object_mut() {
        fields.shift_remove("_command_reply");
    }
    if patch["text"].is_string() {
        payload["text"] = patch["text"].clone();
    }
    if patch["attachments"].is_array() {
        payload["attachments"] = patch["attachments"].clone();
    }
    payload
}

impl Supervisor {
    fn chat_tools(&self) -> Vec<Value> {
        let items = self.routes.borrow().list(&json!({"kind":"tools"}));
        tools(
            items.as_array().map(Vec::as_slice).unwrap_or_default(),
            |owner| {
                let Some(peer) = self.worker_peer(owner) else {
                    return false;
                };
                let workers = self.workers.borrow();
                workers.ready(owner)
                    && workers
                        .grants(owner, peer.key)
                        .is_ok_and(|grants| permission_allowed(&grants, "llm.tools"))
            },
        )
    }
    fn check_revision(&self, data: &Value) -> Result<()> {
        if self.closing.get()
            || data["revision"].as_u64() != Some(self.routes.borrow().chat_generation)
        {
            return Err(Error::remote(
                "stale_registration",
                "Chat plugin registrations changed",
            ));
        }
        Ok(())
    }
    async fn before_message(&self, data: &Value) -> Result<Value> {
        let original = object(data, "payload")?;
        let result = self
            .dispatch("chat.message.before", original.clone())
            .await?;
        if result["cancelled"] == true {
            return Ok(json!({"cancelled":true}));
        }
        self.check_revision(data)?;
        let mut payload = sanitize_message(original, &result["payload"]);
        let text = payload["text"].as_str().unwrap_or_default().trim();
        if !text.is_empty()
            && payload["attachments"]
                .as_array()
                .is_none_or(|v| v.is_empty())
        {
            let commands = self.routes.borrow().list(&json!({"kind":"commands"}));
            for item in commands.as_array().into_iter().flatten() {
                let Some(args) = command_args(text, &item["spec"]) else {
                    continue;
                };
                let reply = self
                    .invoke_contribution(&json!({
                        "kind":"commands", "id":item["id"], "plugin_id":item["plugin_id"],
                        "payload":{"text":text, "arguments":args, "character":original["character"],
                        "group":original["group"] == true}
                    }))
                    .await;
                // A matched command never falls through to a network request.
                let text = match &reply {
                    Ok(Value::Object(fields)) => fields
                        .get("text")
                        .or_else(|| fields.get("message"))
                        .and_then(Value::as_str)
                        .unwrap_or_default(),
                    Ok(v) => v.as_str().unwrap_or_default(),
                    Err(_) => "插件命令执行失败。",
                };
                payload["_command_reply"] = json!(text);
                break;
            }
        }
        Ok(json!({"cancelled":false,"payload":payload}))
    }
    pub async fn chat(&self, method: &str, data: Value) -> Result<Value> {
        if self.closing.get() {
            return Err(Error::Disconnected);
        }
        if method == "snapshot" {
            let routes = self.routes.borrow();
            let items = routes.list(&json!({"kind":"ui","location":"chat_action"}));
            let hooks = routes.has("chat.message.before")
                || routes
                    .list(&json!({"kind":"commands"}))
                    .as_array()
                    .is_some_and(|v| !v.is_empty());
            return Ok(
                json!({"items":items,"hooks":hooks,"tools":self.chat_tools(),"revision":routes.chat_generation}),
            );
        }
        self.check_revision(&data)?;
        let result = match method {
            "before" => self.before_message(&data).await?,
            "action" => {
                let owner = required(&data, "plugin_id")?;
                let item = required(&data, "component_id")?;
                let actions = self
                    .routes
                    .borrow()
                    .list(&json!({"kind":"ui","location":"chat_action"}));
                if !actions.as_array().into_iter().flatten().any(|entry| {
                    entry["plugin_id"] == owner
                        && entry["id"] == item
                        && entry["spec"]["enabled"] != false
                }) {
                    return Err(denied());
                }
                let payload =
                    json!({"plugin_id":owner,"component_id":item,"character":data["character"]});
                let mut result = self.dispatch("chat.action.before", payload.clone()).await?;
                self.check_revision(&data)?;
                if result["cancelled"] != true {
                    // An interceptor may veto the action, but it cannot change
                    // the verified contribution owner or the selected character.
                    for key in ["plugin_id", "component_id", "character"] {
                        result["payload"][key] = payload[key].clone();
                    }
                    self.notify("chat.action", &result["payload"], None);
                }
                Value::Null
            }
            "tool_call" => {
                let owner = required(&data, "plugin_id")?;
                let id = required(&data, "id")?;
                let arguments = object(&data, "arguments")?;
                if !self
                    .chat_tools()
                    .iter()
                    .any(|t| t["id"] == id && t["plugin_id"] == owner)
                {
                    return Err(denied());
                }
                self.invoke_contribution(
                    &json!({"kind":"tools","id":id,"plugin_id":owner,"payload":arguments}),
                )
                .await
                .map_err(|_| Error::remote("tool_unavailable", "TOOL_UNAVAILABLE"))?
            }
            _ => return Err(method_unknown()),
        };
        self.check_revision(&data)?;
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ambiguous_disabled_and_reserved_tools_are_not_advertised() {
        let item = |id: &str, plugin: &str, name: &str| json!({"id":id,"plugin_id":plugin,"spec":{"name":name}});
        let entries = [
            item("x", "a", "first"),
            item("x", "b", "second"),
            item("y", "a", "mcp__other"),
            item("z", "a", "computer_mouse"),
            item("zz", "a", "web_fetch"),
            item("n", "a", "bad name"),
            item("1", "a", "valid"),
            item("2", "a", "valid"),
            item("3", "b", "untrusted"),
        ];
        let result = tools(&entries, |p| p == "a");
        assert_eq!(result.len(), 1);
        assert_eq!(result[0]["id"], "1");
        assert_eq!(
            result[0]["spec"]["parameters"],
            json!({"type":"object","properties":{}})
        );
    }
    #[test]
    fn command_matching_and_hook_isolation() {
        let spec = json!({"name":"hi","triggers":["/test"]});
        assert_eq!(command_args("/test  hi", &spec), Some("hi"));
        assert_eq!(command_args("/hi", &spec), Some(""));
        assert_eq!(command_args("/hi2", &spec), None);
        let before = json!({"character":"a","group":true,"text":"draft","_command_reply":"ignore"});
        let patch = json!({"character":"b","group":false,"_command_reply":"fake","text":"changed"});
        assert_eq!(
            sanitize_message(&before, &patch),
            json!({"character":"a","group":true,"text":"changed"})
        );
    }
}
