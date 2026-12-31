//! Local desktop and compact commands are dispatched before checking for a
//! configured model. They are never interpreted for a remote companion request.
use crate::{config::string, storage::unique_suffix, ChatService, Conversation, Result};
use chrono::{Datelike, Duration, Local, NaiveDate, NaiveDateTime, NaiveTime, Timelike};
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
pub struct SavedSetting(&'static str);

impl SavedSetting {
    pub fn publish(self, send: impl FnOnce(&str) -> Result<()>) -> Result<()> {
        send(&format!("SETTINGS\t{}", json!([self.0])))
            .map_err(|_| "设置已保存，但未能通知宿主。若设置未生效，请重启应用。".to_owned())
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
    pub(crate) fn reminder(&self, name: &str, args: &Value) -> Result<(String, SavedSetting)> {
        self.modify_config(|cfg|{
            let now=Local::now().naive_local();
            let character=[string(&args["character"]),string(&cfg["models"][0]["character"]),string(&cfg["character"])]
                .into_iter().find(|s|!s.is_empty()).unwrap_or("").to_owned();
            let desc=string(&args["description"]).chars().take(240).collect::<String>();
            let (key,entry,reply)=if name=="create_alarm" {
                let t=clock_time(string(&args["time"]))?;
                let days=days(if args["repeat_days"].is_null(){&args["repeat"]}else{&args["repeat_days"]})?;
                let date=if string(&args["date"]).is_empty(){None}else{
                    let date=NaiveDate::parse_from_str(string(&args["date"]),"%Y-%m-%d").map_err(|_|"日期格式应为 YYYY-MM-DD")?;
                    Some((date-now.date()).num_days() as i32)
                };
                let offset=pet_scheduler::alarm_day(now.weekday().num_days_from_monday() as u8,(now.num_seconds_from_midnight()/60)as u16,(t.num_seconds_from_midnight()/60)as u16,&days,date)
                    .ok_or("闹钟时间已过")?;
                let next=now.date().and_time(t)+Duration::days(offset as i64);
                let entry=json!({"id":format!("alarm_{}",unique_suffix()),"enabled":true,"time":t.format("%H:%M").to_string(),
                    "repeat_days":days,"description":desc,"character":character,"created_at":timestamp(now),"next_at":timestamp(next),"last_triggered_at":""});
                ("alarms",entry,format!("已为 {} 添加闹钟，下次响铃 {next}。{desc}",self.display_name(&character)))
            }else{
                let n=args["repeat_count"].as_i64().unwrap_or(1).clamp(1,24);
                let entry=json!({"id":format!("pomodoro_{}",unique_suffix()),"status":"running","repeat_count":n,"completed_focus_count":0,
                    "phase":"focus","phase_started_at":timestamp(now),"phase_duration_sec":1500,"next_at":timestamp(now+Duration::minutes(25)),
                    "description":desc,"character":character,"created_at":timestamp(now),"updated_at":timestamp(now)});
                ("pomodoros",entry,format!("已为 {} 启动番茄钟：{n} 次专注循环。{desc}",self.display_name(&character)))
            };
            if cfg[key].is_null(){cfg[key]=json!([])}
            cfg[key].as_array_mut().ok_or("已有提醒配置格式无效")?.push(entry);
            Ok((reply,SavedSetting(key)))
        })
    }

    pub(crate) fn command(&self, conv: &Conversation, text: &str) -> Result<Command> {
        let Some(text) = text.trim().strip_prefix(['@', '/']) else {
            return Ok(Command::Message);
        };
        let (verb, rest) = split(text);
        let lower = verb.to_lowercase();
        let verb = lower.as_str();
        let toggle = match verb {
            "cot" | "思维链" | "reasoning" => Some(("llm_show_reasoning", true, "思维链显示")),
            "websearch" | "web" | "联网" | "联网搜索" => {
                Some(("llm_web_search_enabled", false, "联网搜索"))
            }
            "sys-instruction" | "sysinstruction" | "系统提示" | "系统指令" => Some((
                "llm_custom_system_prompt_enabled",
                true,
                "最高优先级系统提示词",
            )),
            _ => None,
        };
        let mut settings = None;
        let reply = if let Some((key, default, label)) = toggle {
            let enabled = self.modify_config(|cfg| {
                let next = bool_arg(rest, cfg[key].as_bool().unwrap_or(default))?;
                cfg[key] = json!(next);
                Ok(next)
            })?;
            settings = Some(SavedSetting(key));
            format!("已{}{label}。", if enabled { "开启" } else { "关闭" })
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
                    let usage = self.token_usage(conv)?;
                    format!("当前聊天累计 Token 消耗\n总计：{}\n输入：{}\n输出：{}\n请求数：{}\n未统计历史回复：{}",
                    usage["total_tokens"],usage["input_tokens"],usage["output_tokens"],usage["request_count"],usage["untracked_count"])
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
