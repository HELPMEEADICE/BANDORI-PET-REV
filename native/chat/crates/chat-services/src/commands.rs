//! Local desktop and compact commands are dispatched before checking for a
//! configured model. They are never interpreted for a remote companion request.
use crate::{
    config::string, model::Source, storage::unique_suffix, tools::Tools, CancelToken, ChatService,
    Conversation, Result,
};
use chrono::{Datelike, Duration, Local, NaiveDate, NaiveDateTime, NaiveTime, Timelike};
use pet_agent::usage;
use serde_json::{json, Value};

pub(crate) enum Command {
    Message,
    Notify {
        text: String,
        settings: Option<SavedSetting>,
    },
    Auto(String),
}

/// A completed transaction publishes the changed key only. The owner reloads
/// its current value from disk. Never disclose reminder text on a shared ring.
#[derive(Debug, Clone, Copy)]
pub struct SavedSetting {
    key: &'static str,
    warning: &'static str,
}

fn tr(cfg: &Value, key: &str) -> &'static str {
    pet_agent::translation(string(&cfg["language"]), key).unwrap_or("")
}

impl SavedSetting {
    fn new(cfg: &Value, key: &'static str) -> Self {
        Self {
            key,
            warning: tr(cfg, "ChatCommand.runtime_sync_failed"),
        }
    }
    pub fn publish(self, send: impl FnOnce(&str) -> Result<()>) -> Result<()> {
        send(&format!("SETTINGS\t{}", json!([self.key]))).map_err(|_| self.warning.to_owned())
    }
}

fn bool_arg(arg: &str, old: bool) -> Result<bool> {
    match arg.trim().to_ascii_lowercase().as_str() {
        "" => Ok(!old),
        "on" | "true" | "1" | "yes" | "y" | "enable" | "enabled" | "show" | "开" | "开启"
        | "启用" | "打开" | "显示" | "是" | "要" => Ok(true),
        "off" | "false" | "0" | "no" | "n" | "disable" | "disabled" | "hide" | "关" | "关闭"
        | "禁用" | "停用" | "隐藏" | "否" | "不要" => Ok(false),
        _ => Err("无法识别的开关参数。请使用 开/关 或 on/off。".into()),
    }
}

fn split(text: &str) -> (&str, &str) {
    text.trim()
        .split_once(char::is_whitespace)
        .map(|(a, b)| (a, b.trim()))
        .unwrap_or((text.trim(), ""))
}

fn clock_time(input: &str) -> Result<NaiveTime> {
    let digits = input.replace([':', '：'], "");
    if digits.is_empty() || digits.len() > 4 || !digits.bytes().all(|x| x.is_ascii_digit()) {
        return Err("用法：@clock 0930 [描述]".into());
    }
    let n = digits.parse::<u32>().map_err(|e| e.to_string())?;
    let (h, m) = if digits.len() < 3 {
        (n, 0)
    } else {
        (n / 100, n % 100)
    };
    NaiveTime::from_hms_opt(h, m, 0).ok_or("时钟时间无效".into())
}

fn timestamp(t: NaiveDateTime) -> String {
    t.format("%Y-%m-%dT%H:%M:%S").to_string()
}

fn days(value: &Value) -> Result<Vec<u8>> {
    if let Some(rows) = value.as_array() {
        return rows
            .iter()
            .map(|v| {
                v.as_u64()
                    .filter(|&d| d < 7)
                    .map(|d| d as u8)
                    .ok_or_else(|| "重复日期必须为 0 到 6".into())
            })
            .collect();
    }
    match string(value).to_ascii_lowercase().as_str() {
        "daily" | "everyday" | "每天" | "每日" => Ok((0..7).collect()),
        "weekdays" | "workdays" | "工作日" => Ok((0..5).collect()),
        "weekends" | "周末" => Ok(vec![5, 6]),
        "" | "once" | "none" | "no_repeat" | "不重复" | "单次" => Ok(vec![]),
        _ => Err("重复日期无效".into()),
    }
}

impl ChatService {
    /// Scan original rows in bounded, reverse-ID pages. This is deliberately
    /// a local estimate: @tokens must not read attachment contents, discover
    /// MCP tools, contact the model or submit the user's next message.
    pub(crate) fn context_usage(
        &self,
        conv: &Conversation,
        cfg: &Value,
        source: Source,
        cancel: &CancelToken,
    ) -> Result<Value> {
        let character = conv.members.first().ok_or("缺少聊天角色")?;
        let compact = source == Source::Compact;
        let limit = usage::history_limit(cfg, compact);
        let mut system = self.system_prompt(cfg, conv, character)?;
        let mut tool_cfg = std::borrow::Cow::Borrowed(cfg);
        if conv.is_group() {
            tool_cfg.to_mut()["llm_auto_continue_enabled"] = json!(false);
        }
        let mut tools = Tools::builtins(&tool_cfg);
        if source == Source::Local && cfg["computer_use_enabled"] == true {
            system.push_str("\n\n");
            system.push_str(&crate::computer::instructions(cfg));
            tools.bind_computer(cfg);
        } else if !compact {
            tools.bind_desktop_plugins(self);
        }
        let mut body = json!({"messages":[{"role":"system","content":system}]});
        tools.apply(&mut body, cfg["llm_api_mode"] == "responses");
        let context = usage::request(&body);
        let budget = cfg["llm_context_token_budget"].as_u64().unwrap_or(0);
        let mut remaining = if budget == 0 {
            u64::MAX
        } else {
            budget.saturating_sub(context)
        };
        let before = self.companion_revision()?;
        let mut history = usage::HistoryUsage::new(context, limit);
        let mut next_tokens = 0u64;
        let mut next_count = 0usize;
        let mut next_done = false;
        let mut tracked = usage::Usage::default();
        let mut tracked_count = 0u64;
        let mut count = 0usize;
        let mut cursor = None;
        loop {
            if cancel.is_cancelled() {
                return Err("已取消".into());
            }
            let rows = self.history(conv, cursor, 128)?;
            let Some(first) = rows.first() else { break };
            cursor = Some(first.id);
            for message in rows.into_iter().rev() {
                count += 1;
                let tokens = usage::text(&message.content);
                let reported = &message.tool_trace["llm_usage"];
                if message.role == "assistant" && reported.is_object() {
                    tracked.merge(usage::Usage::normalize(reported));
                    tracked_count += 1;
                }
                history.add(
                    &message.role,
                    tokens,
                    &message.reasoning,
                    reported.is_object(),
                );
                if !next_done && (limit == 0 || next_count < limit) {
                    let cost = 3 + usage::text(&message.role) + tokens;
                    if cost > remaining {
                        next_done = true;
                    } else {
                        next_count += 1;
                        next_tokens += cost;
                        remaining -= cost;
                    }
                }
            }
        }
        if self.companion_revision()? != before {
            return Err("聊天记录已变更，请重新查询。".into());
        }
        tracked.merge(history.estimate);
        Ok(json!({
            "input_tokens":tracked.input_tokens,"output_tokens":tracked.output_tokens,
            "total_tokens":tracked.total_tokens,"estimated":tracked.estimated,
            "request_count":tracked_count+history.requests,"estimated_request_count":history.requests,
            "untracked_count":0,"message_count":count,"next_history_message_count":next_count,
            "history_message_limit":limit,"next_history_tokens":next_tokens,
            "next_context_tokens":context,"next_input_tokens":context+next_tokens
        }))
    }

    pub(crate) fn reminder(&self, name: &str, args: &Value) -> Result<(String, SavedSetting)> {
        self.modify_config(|cfg| self.insert_reminder(cfg, name, args))
    }

    fn insert_reminder(
        &self,
        cfg: &mut Value,
        name: &str,
        args: &Value,
    ) -> Result<(String, SavedSetting)> {
        let now = Local::now().naive_local();
        let character = [
            string(&args["character"]),
            string(&cfg["models"][0]["character"]),
            string(&cfg["character"]),
        ]
        .into_iter()
        .find(|s| !s.is_empty())
        .unwrap_or("")
        .to_owned();
        let display = if character.is_empty() {
            tr(cfg, "ChatCommand.default_character")
        } else {
            self.display_name(&character)
        };
        let desc = string(&args["description"])
            .chars()
            .take(240)
            .collect::<String>();
        let (key, entry, reply) = match name {
            "create_alarm" => {
                let t = clock_time(string(&args["time"]))
                    .map_err(|_| tr(cfg, "ChatCommand.clock_usage"))?;
                let days = days(if args["repeat_days"].is_null() {
                    &args["repeat"]
                } else {
                    &args["repeat_days"]
                })?;
                let date = if string(&args["date"]).is_empty() {
                    None
                } else {
                    let date = NaiveDate::parse_from_str(string(&args["date"]), "%Y-%m-%d")
                        .map_err(|_| "日期格式应为 YYYY-MM-DD")?;
                    Some((date - now.date()).num_days() as i32)
                };
                let offset = pet_scheduler::alarm_day(
                    now.weekday().num_days_from_monday() as u8,
                    (now.num_seconds_from_midnight() / 60) as u16,
                    (t.num_seconds_from_midnight() / 60) as u16,
                    &days,
                    date,
                )
                .ok_or_else(|| tr(cfg, "ChatCommand.clock_range"))?;
                let next = now.date().and_time(t) + Duration::days(offset as i64);
                let time = t.format("%H:%M").to_string();
                let entry = json!({"id":format!("alarm_{}",unique_suffix()),"enabled":true,"time":time,
                        "repeat_days":days,"description":desc,"character":character,"created_at":timestamp(now),"next_at":timestamp(next),"last_triggered_at":""});
                let key = if desc.is_empty() {
                    "ChatCommand.clock_added_no_desc"
                } else {
                    "ChatCommand.clock_added"
                };
                let text = tr(cfg, key)
                    .replace("{time}", &time)
                    .replace("{next_at}", &next.to_string());
                ("alarms", entry, text)
            }
            "start_pomodoro" => {
                let n = args["repeat_count"].as_i64().unwrap_or(1).clamp(1, 24);
                let entry = json!({"id":format!("pomodoro_{}",unique_suffix()),"status":"running","repeat_count":n,"completed_focus_count":0,
                        "phase":"focus","phase_started_at":timestamp(now),"phase_duration_sec":1500,"next_at":timestamp(now+Duration::minutes(25)),
                        "description":desc,"character":character,"created_at":timestamp(now),"updated_at":timestamp(now)});
                let key = if desc.is_empty() {
                    "ChatCommand.pomodoro_added_no_desc"
                } else {
                    "ChatCommand.pomodoro_added"
                };
                (
                    "pomodoros",
                    entry,
                    tr(cfg, key).replace("{count}", &n.to_string()),
                )
            }
            _ => return Err("不支持的提醒类型".into()),
        };
        if cfg[key].is_null() {
            cfg[key] = json!([])
        }
        cfg[key]
            .as_array_mut()
            .ok_or("已有提醒配置格式无效")?
            .push(entry);
        let reply = reply
            .replace("{character}", display)
            .replace("{desc}", &desc);
        Ok((reply, SavedSetting::new(cfg, key)))
    }

    pub(crate) fn command(
        &self,
        conv: &Conversation,
        text: &str,
        cfg: &Value,
        source: Source,
        cancel: &CancelToken,
    ) -> Result<Command> {
        let Some(text) = text.trim().strip_prefix(['@', '/']) else {
            return Ok(Command::Message);
        };
        let (verb, rest) = split(text);
        let lower = verb.to_lowercase();
        let verb = lower.as_str();
        let toggle = match verb {
            "cot" | "思维链" | "reasoning" => {
                Some(("llm_show_reasoning", true, "ChatCommand.label_cot"))
            }
            "websearch" | "web" | "联网" | "联网搜索" => Some((
                "llm_web_search_enabled",
                false,
                "ChatCommand.label_websearch",
            )),
            "sys-instruction" | "sysinstruction" | "系统提示" | "系统指令" => Some((
                "llm_custom_system_prompt_enabled",
                true,
                "ChatCommand.label_sys_instruction",
            )),
            _ => None,
        };
        let mut settings = None;
        let reply = if let Some((key, default, label)) = toggle {
            let label = tr(cfg, label);
            let state = |enabled| {
                tr(
                    cfg,
                    if enabled {
                        "ChatCommand.state_on"
                    } else {
                        "ChatCommand.state_off"
                    },
                )
            };
            let (enabled, hint) = self.modify_config(|cfg| {
                let current = cfg[key].as_bool().unwrap_or(default);
                let next = bool_arg(rest, current).map_err(|_| {
                    tr(cfg, "ChatCommand.toggle_bad_arg")
                        .replace("{label}", label)
                        .replace("{state}", state(current))
                })?;
                cfg[key] = json!(next);
                let hint = key == "llm_custom_system_prompt_enabled"
                    && next
                    && string(&cfg["llm_custom_system_prompt"]).is_empty();
                Ok((next, hint))
            })?;
            settings = Some(SavedSetting::new(cfg, key));
            let mut message = tr(cfg, "ChatCommand.toggle_done")
                .replace("{state}", state(enabled))
                .replace("{label}", label);
            if hint {
                message.push('\n');
                message.push_str(tr(cfg, "ChatCommand.sys_instruction_empty"));
            }
            message
        } else {
            match verb {
                "clock" | "时钟" | "闹钟" | "pomodoro" | "番茄" | "番茄钟" => {
                    let (first, description) = split(rest);
                    let (name, args) = if matches!(verb, "clock" | "时钟" | "闹钟") {
                        (
                            "create_alarm",
                            json!({"time":first,"description":description}),
                        )
                    } else {
                        let count = first.parse::<i64>().ok();
                        (
                            "start_pomodoro",
                            json!({"repeat_count":count.unwrap_or(1),"description":if count.is_some(){description}else{rest}}),
                        )
                    };
                    let (message, changes) = self.reminder(name, &args)?;
                    settings = Some(changes);
                    message
                }
                "tokens" | "token" | "令牌" | "令牌用量" | "token消耗" => {
                    let stats = self.context_usage(conv, cfg, source, cancel)?;
                    usage::summary(string(&cfg["language"]), &stats)
                }
                "auto" | "自动" => {
                    if !conv.is_group() {
                        "自动聊天仅在群聊中可用。".into()
                    } else {
                        match rest.to_lowercase().as_str() {
                            "off" | "false" | "0" | "关" | "关闭" | "停用" | "stop" | "结束" => {
                                "自动聊天模式未开启。".into()
                            }
                            "on" | "true" | "1" | "开" | "开启" | "启用" | "start" | "开始" => {
                                return Ok(Command::Auto(String::new()))
                            }
                            _ => return Ok(Command::Auto(rest.into())),
                        }
                    }
                }
                "stop" | "停止" => "当前没有正在生成的回复。".into(),
                "memory" | "记忆" | "status" | "状态" => {
                    let mut lines = Vec::new();
                    for character in &conv.members {
                        let ctx = self.relationship(character)?;
                        lines.push(format!("【{}】", self.display_name(character)));
                        if matches!(verb, "status" | "状态") {
                            let s = &ctx["state"];
                            lines.push(format!(
                                "好感度 {}，信任 {}，熟悉度 {}，当前心情 {}（{}/100）",
                                s["affection"],
                                s["trust"],
                                s["familiarity"],
                                string(&s["mood"]),
                                s["mood_intensity"]
                            ));
                        } else {
                            let prev = lines.len();
                            for section in ["global_memories", "memories"] {
                                for memory in ctx[section].as_array().into_iter().flatten() {
                                    lines.push(format!("· {}", string(&memory["content"])))
                                }
                            }
                            if prev == lines.len() {
                                lines.push("暂无明确记录。".into())
                            }
                        }
                    }
                    lines.join("\n")
                }
                "remember" | "记住" if !rest.is_empty() => {
                    for character in &conv.members {
                        self.call("add_character_memory",&json!({"character":character,"user_key":self.user_key(),"kind":"manual","content":format!("用户希望我记住：{rest}"),"importance":95}))?;
                        self.call("apply_relationship_delta",&json!({"character":character,"user_key":self.user_key(),"trust_delta":1,"familiarity_delta":1,"mood":"soft","mood_intensity":42,"event_type":"manual_memory","reason":"用户手动添加长期记忆"}))?;
                    }
                    format!("已记住：{rest}")
                }
                "forget" | "忘记" if !rest.is_empty() => {
                    let mut count = 0;
                    for character in &conv.members {
                        count+=self.call("delete_character_memories_like",&json!({"character":character,"user_key":self.user_key(),"query":rest}))?.as_u64().unwrap_or_default()
                    }
                    format!("已删除 {count} 条包含“{rest}”的长期记忆。")
                }
                "affection" | "好感度" | "trust" | "信任" | "familiarity" | "熟悉度"
                | "setmood" | "当前心情" => {
                    let n = rest
                        .parse::<i64>()
                        .map_err(|_| "请输入 0-100 的数字。")?
                        .clamp(0, 100);
                    let (field, label) = match verb {
                        "affection" | "好感度" => ("affection", "好感度"),
                        "trust" | "信任" => ("trust", "信任"),
                        "familiarity" | "熟悉度" => ("familiarity", "熟悉度"),
                        _ => ("mood_intensity", "当前心情"),
                    };
                    for character in &conv.members {
                        let mut args =
                            json!({"user_key":self.user_key(),"character":character,(field):n});
                        if field == "mood_intensity" {
                            args["mood"] = json!(pet_memory::mood(n as f64));
                        }
                        self.call("upsert_relationship_state", &args)?;
                    }
                    format!("{label} 已设置为：{n}/100")
                }
                _ => return Ok(Command::Message),
            }
        };
        Ok(Command::Notify {
            text: reply,
            settings,
        })
    }
}
