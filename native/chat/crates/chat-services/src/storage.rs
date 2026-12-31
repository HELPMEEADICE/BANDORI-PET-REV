use crate::{config::string, ChatService, Conversation, Message, Result};
use chrono::Local;
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    sync::atomic::{AtomicU64, Ordering},
};

pub(crate) fn unique_suffix() -> String {
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    format!(
        "{:x}{:x}{:x}",
        std::process::id(),
        Local::now().timestamp_nanos_opt().unwrap_or_default(),
        SEQUENCE.fetch_add(1, Ordering::Relaxed)
    )
}

fn members(input: &[String]) -> Result<Vec<String>> {
    let mut keys = HashSet::new();
    let mut result = Vec::new();
    for k in input {
        let k = k.trim();
        if k.is_empty() || k.contains(['|', '/', '\\', ':', '\0']) || matches!(k, "." | "..") {
            return Err("无效角色".into());
        }
        if keys.insert(k) {
            result.push(k.to_owned());
        }
    }
    if result.is_empty() {
        return Err("未选择聊天角色".into());
    }
    Ok(result)
}

impl Conversation {
    pub fn is_group(&self) -> bool {
        self.members.len() > 1
    }
    pub fn key(&self) -> String {
        if !self.is_group() {
            return self.members.first().cloned().unwrap_or_default();
        }
        let mut sorted = self.members.clone();
        sorted.sort_by_key(|s| s.to_lowercase());
        format!("__group__:{}", sorted.join("|"))
    }

    fn op(&self, private: &'static str, group: &'static str) -> &'static str {
        if self.is_group() {
            group
        } else {
            private
        }
    }
}

impl ChatService {
    pub(crate) fn call(&self, op: &str, args: &Value) -> Result<Value> {
        self.inner.db.call(op, args).map_err(|e| e.to_string())
    }

    /// An opaque id from a stale widget or external request must not be allowed
    /// to address a private conversation owned by a different profile.
    pub(crate) fn args(&self, conv: &Conversation) -> Result<Value> {
        if conv.user_key != self.user_key()
            || conv.id.is_empty()
            || members(&conv.members)? != conv.members
        {
            return Err("无效会话或当前用户身份已更改".into());
        }
        if conv.is_group() {
            Ok(json!({"user_key":conv.user_key, "group_key":conv.key(), "conversation_id":conv.id}))
        } else {
            let id = conv.id.parse::<i64>().map_err(|_| "无效会话编号")?;
            let exists: bool = self.inner.db.with_connection(|c| {
                Ok(c.query_row("SELECT EXISTS(SELECT 1 FROM conversations WHERE id=? AND character=? AND user_key=?)",
                    (id, &conv.members[0], &conv.user_key), |row|row.get(0))?)
            }).map_err(|e| e.to_string())?;
            if !exists {
                return Err("找不到当前用户的会话".into());
            }
            Ok(
                json!({"conversation_id":id,"conv_id":id,"user_key":conv.user_key,"character":conv.members[0]}),
            )
        }
    }

    pub fn new_conversation(&self, input: &[String]) -> Result<Conversation> {
        let members = members(input)?;
        let id = if members.len() == 1 {
            self.call(
                "create_conversation",
                &json!({"character":members[0], "title":"", "user_key": self.user_key()}),
            )?
            .to_string()
        } else {
            format!("group-{}", unique_suffix())
        };
        Ok(Conversation {
            id,
            members,
            user_key: self.user_key().into(),
            title: String::new(),
            updated_at: Local::now().format("%Y-%m-%d %H:%M:%S").to_string(),
        })
    }

    fn summary(&self, members: &[String], row: &Value) -> Conversation {
        let group = members.len() > 1;
        let mut title = string(&row["title"]);
        if title.is_empty() {
            title = string(
                &row[if group {
                    "content"
                } else {
                    "last_message_content"
                }],
            );
            if group && title.starts_with('【') {
                if let Some((_, body)) = title.split_once("】\n") {
                    title = body;
                }
            }
        }
        let stamp = string(&row["last_message_at"]);
        Conversation {
            members: members.to_vec(),
            user_key: self.user_key().into(),
            id: if group {
                string(&row["conversation_id"]).into()
            } else {
                row["id"].to_string()
            },
            title: title.chars().take(100).collect(),
            updated_at: if stamp.is_empty() {
                string(&row["created_at"])
            } else {
                stamp
            }
            .to_owned(),
        }
    }

    pub fn latest_private(&self, character: &str) -> Result<Option<Conversation>> {
        let members = members(&[character.to_owned()])?;
        let row = self.call(
            "get_last_conversation",
            &json!({"user_key":self.user_key(),"character":members[0]}),
        )?;
        Ok(row.is_object().then(|| self.summary(&members, &row)))
    }

    /// One user-scoped query for the whole private sidebar. The timeline
    /// preview uses the latest message rather than a custom conversation title.
    pub fn private_conversations(&self) -> Result<Vec<Conversation>> {
        let rows = self.call("get_conversations", &json!({"user_key":self.user_key()}))?;
        let mut result = Vec::new();
        for row in rows.as_array().into_iter().flatten() {
            let character = string(&row["character"]);
            if character.is_empty() {
                continue;
            }
            let mut item = self.summary(&[character.into()], row);
            if !string(&row["last_message_content"]).is_empty() {
                item.title = string(&row["last_message_content"])
                    .chars()
                    .take(100)
                    .collect();
            }
            result.push(item)
        }
        Ok(result)
    }

    /// Compare revisions on one SQLite connection only. Both total_changes
    /// and data_version can have the same initial values after a reopen.
    pub fn companion_revision(&self) -> Result<Value> {
        let revision = self.call("change_revision", &json!({}))?;
        Ok(json!([self.inner.connection_id, revision]))
    }

    /// All private summaries for the active profile in companion wire format.
    /// The gateway applies its character filter and page limit after this query.
    pub fn companion_conversations(&self) -> Result<Vec<Value>> {
        fn epoch(value: &Value) -> i64 {
            chrono::NaiveDateTime::parse_from_str(string(value), "%Y-%m-%d %H:%M:%S")
                .ok()
                .and_then(|time| time.and_local_timezone(Local).earliest())
                .map_or(0, |time| time.timestamp_millis())
        }
        self.settings()?;
        let rows=self.inner.db.with_connection(|db|{
            pet_db::value::query(db,
                "SELECT c.id,c.character,c.title,c.created_at,latest.created_at AS last_message_at,
                    substr(latest.content,1,96) AS preview,
                    (SELECT substr(first.content,1,32) FROM messages first
                     WHERE first.conversation_id=c.id AND first.role='user' ORDER BY first.id LIMIT 1) AS first_user
                 FROM conversations c LEFT JOIN messages latest
                   ON latest.id=(SELECT MAX(m.id) FROM messages m WHERE m.conversation_id=c.id)
                 WHERE c.user_key=? AND (latest.id IS NOT NULL OR c.temporary_background!='')
                 ORDER BY COALESCE(latest.created_at,c.created_at) DESC,c.id DESC",
                 &[json!(self.user_key())])
        }).map_err(|e|e.to_string())?;
        Ok(rows.into_iter().map(|row|{
            let title=string(&row["title"]);
            let title=if title.is_empty(){row["first_user"].as_str().unwrap_or_default().replace('\n'," ")}else{title.into()};
            json!({
                "id":row["id"].to_string(),"characterId":string(&row["character"]),
                "title":title,"preview":row["preview"].as_str().unwrap_or_default().replace('\n'," "),
                "createdAt":epoch(&row["created_at"]),"updatedAt":epoch(&row["last_message_at"])
            })
        }).collect())
    }

    pub fn conversations(&self, input: &[String]) -> Result<Vec<Conversation>> {
        let members = members(input)?;
        let mut args = json!({"user_key":self.user_key()});
        let op = if members.len() == 1 {
            args["character"] = json!(members[0]);
            "get_conversations"
        } else {
            args["group_key"] = json!(Conversation {
                members: members.clone(),
                ..Default::default()
            }
            .key());
            "get_group_conversations"
        };
        let rows = self.call(op, &args)?;
        Ok(rows
            .as_array()
            .into_iter()
            .flatten()
            .map(|r| self.summary(&members, r))
            .collect())
    }

    pub fn group_chats(&self) -> Result<Vec<Conversation>> {
        let rows = self.call("get_group_chats", &json!({"user_key":self.user_key()}))?;
        let mut result = Vec::new();
        for row in rows.as_array().into_iter().flatten() {
            let Some(raw) = string(&row["group_key"]).strip_prefix("__group__:") else {
                continue;
            };
            let Ok(chars) = members(&raw.split('|').map(String::from).collect::<Vec<_>>()) else {
                continue;
            };
            if chars.len() > 1 {
                result.push(self.summary(&chars, row))
            }
        }
        Ok(result)
    }

    pub fn group_name(&self, conv: &Conversation) -> Result<String> {
        if !conv.is_group() {
            return Err("不是群聊".into());
        }
        Ok(string(&self.call("get_group_display_name", &self.args(conv)?)?).into())
    }

    pub fn rename_group(&self, conv: &Conversation, name: &str) -> Result<()> {
        if !conv.is_group() {
            return Err("不是群聊".into());
        }
        let mut args = self.args(conv)?;
        args["display_name"] = json!(name.trim());
        self.call("set_group_display_name", &args).map(drop)
    }

    pub fn delete_conversation(&self, conv: &Conversation) -> Result<()> {
        let args = self.args(conv)?;
        let removed = self.call(
            conv.op(
                "get_conversation_attachment_payloads",
                "get_group_conversation_attachment_payloads",
            ),
            &args,
        )?;
        self.call(
            conv.op("delete_conversation", "delete_group_conversation"),
            &args,
        )?;
        self.release_attachments(&removed);
        Ok(())
    }

    /// Remove every thread and temporary background for this user's group in
    /// one transaction. Group names are shared metadata, so leave them intact.
    pub fn delete_group(&self, conv: &Conversation) -> Result<()> {
        if !conv.is_group()
            || conv.user_key != self.user_key()
            || members(&conv.members)? != conv.members
        {
            return Err("无效群聊".into());
        }
        let key = conv.key();
        let removed=self.inner.db.with_connection(|db|pet_db::Database::transaction(db,true,|tx|{
            let mut query=tx.prepare("SELECT attachments_json FROM group_messages WHERE group_key=? AND user_key=? AND attachments_json!=''")?;
            let payloads=query.query_map((&key,self.user_key()),|row|row.get::<_,String>(0))?.collect::<std::result::Result<Vec<_>,_>>()?;
            tx.execute("DELETE FROM group_messages WHERE group_key=?1 AND user_key=?2",(&key,self.user_key()))?;
            tx.execute("DELETE FROM group_conversation_backgrounds WHERE group_key=?1 AND user_key=?2",(&key,self.user_key()))?;
            Ok(json!(payloads))
        })).map_err(|e|e.to_string())?;
        self.release_attachments(&removed);
        Ok(())
    }

    pub fn background(&self, conv: &Conversation) -> Result<String> {
        Ok(string(&self.call(
            conv.op(
                "get_conversation_temporary_background",
                "get_group_conversation_temporary_background",
            ),
            &self.args(conv)?,
        )?)
        .into())
    }

    pub fn set_background(&self, conv: &Conversation, text: &str) -> Result<()> {
        let mut args = self.args(conv)?;
        args["content"] = json!(text.trim());
        self.call(
            conv.op(
                "set_conversation_temporary_background",
                "set_group_conversation_temporary_background",
            ),
            &args,
        )
        .map(drop)
    }

    pub fn token_usage(&self, conv: &Conversation) -> Result<Value> {
        self.call(
            conv.op(
                "get_conversation_token_usage",
                "get_group_conversation_token_usage",
            ),
            &self.args(conv)?,
        )
    }

    fn unpack(&self, conv: &Conversation, row: pet_db::history::Message) -> Message {
        let mut character = String::new();
        let mut content = row.content;
        if row.role == "assistant" {
            character = conv.members[0].clone();
            if conv.is_group() {
                if let Some((name, body)) = content
                    .strip_prefix('【')
                    .and_then(|s| s.split_once("】\n"))
                {
                    character = conv
                        .members
                        .iter()
                        .find(|c| c.as_str() == name || self.display_name(c) == name)
                        .cloned()
                        .unwrap_or_else(|| name.into());
                    content = body.to_string();
                }
            }
        }
        let attachments: Vec<Value> =
            serde_json::from_str(&row.attachments_json).unwrap_or_default();
        Message {
            id: row.id,
            role: row.role,
            character,
            content,
            reasoning: row.reasoning_content,
            created_at: row.created_at,
            attachments: attachments
                .into_iter()
                .filter(|item| self.safe_attachment(item).is_some())
                .collect(),
            tool_trace: serde_json::from_str(&row.tool_trace_json).unwrap_or(Value::Null),
        }
    }

    /// Rows are returned in chronological order. Zero requests all history,
    /// matching the unlimited setting. before_id is exclusive.
    pub fn history(
        &self,
        conv: &Conversation,
        before_id: Option<i64>,
        limit: usize,
    ) -> Result<Vec<Message>> {
        let mut args = self.args(conv)?;
        args["before_id"] = json!(before_id);
        if limit > 0 {
            args["limit"] = json!(limit.min(1000));
        }
        self.inner
            .db
            .history(&args, conv.is_group())
            .map(|rows| rows.into_iter().map(|r| self.unpack(conv, r)).collect())
            .map_err(|e| e.to_string())
    }

    pub(crate) fn message(&self, conv: &Conversation, id: i64) -> Result<Message> {
        self.history(conv, id.checked_add(1), 1)?
            .pop()
            .filter(|m| m.id == id)
            .ok_or_else(|| "找不到该消息".into())
    }

    pub(crate) fn stored_content(&self, conv: &Conversation, msg: &Message) -> String {
        if conv.is_group() && msg.role == "assistant" {
            format!("【{}】\n{}", self.display_name(&msg.character), msg.content)
        } else {
            msg.content.clone()
        }
    }

    pub(crate) fn insert(&self, conv: &Conversation, msg: Message) -> Result<Message> {
        let mut args = self.args(conv)?;
        args["role"] = json!(msg.role);
        args["content"] = json!(self.stored_content(conv, &msg));
        args["reasoning_content"] = json!(msg.reasoning);
        args["attachments_json"] = if msg.attachments.is_empty() {
            json!("")
        } else {
            json!(serde_json::to_string(&msg.attachments).map_err(|e| e.to_string())?)
        };
        args["tool_trace_json"] = if msg.tool_trace.is_null() {
            json!("")
        } else {
            json!(msg.tool_trace.to_string())
        };
        let id = self
            .call(conv.op("add_message", "add_group_message"), &args)?
            .as_i64()
            .ok_or("未能写入聊天记录")?;
        Ok(Message {
            id,
            created_at: Local::now().format("%Y-%m-%d %H:%M:%S").to_string(),
            ..msg
        })
    }

    pub fn save_external_reply(&self, conv: &Conversation, text: &str) -> Result<Message> {
        if text.trim().is_empty() || conv.is_group() {
            return Err("无效的私聊回复".into());
        }
        self.insert(
            conv,
            Message {
                role: "assistant".into(),
                content: text.into(),
                character: conv.key(),
                ..Default::default()
            },
        )
    }

    /// Never append a late model completion to a different turn. An IMMEDIATE
    /// transaction also covers edits, deletion or resends from another window.
    pub(crate) fn commit_reply(
        &self,
        conv: &Conversation,
        tail: Option<&Message>,
        msg: Message,
        cancel: &crate::CancelToken,
    ) -> Result<Message> {
        self.settings()?;
        let mut args = self.args(conv)?;
        args["limit"] = json!(1);
        let expected = tail.map(|m| (m.id, self.stored_content(conv, m)));
        let content = self.stored_content(conv, &msg);
        let trace = msg.tool_trace.to_string();
        let id=self.inner.db.with_connection(|db|pet_db::Database::transaction(db,true,|tx|{
            let actual=pet_db::history::query(tx,&args,conv.is_group())?.pop().map(|m|(m.id,m.content));
            if expected!=actual || cancel.is_cancelled(){return Ok(None)}
            if conv.is_group(){
                tx.execute("INSERT INTO group_messages(group_key,conversation_id,user_key,role,content,reasoning_content,attachments_json,tool_trace_json,created_at)
                            VALUES(?,?,?,'assistant',?,?,'',?,datetime('now','localtime'))",
                    (conv.key(),&conv.id,&conv.user_key,&content,&msg.reasoning,&trace))?;
            }else{
                let changed=tx.execute("INSERT INTO messages(conversation_id,role,content,reasoning_content,attachments_json,tool_trace_json,created_at)
                    SELECT id,'assistant',?,?,'',?,datetime('now','localtime') FROM conversations WHERE id=? AND character=? AND user_key=?",
                    (&content,&msg.reasoning,&trace,&conv.id,&conv.members[0],&conv.user_key))?;
                if changed!=1{return Ok(None)}
            }
            if cancel.is_cancelled(){return Err(pet_db::Error::Invalid("已取消回复".into()))}
            Ok(Some(tx.last_insert_rowid()))
        })).map_err(|e|e.to_string())?.ok_or("会话已修改，已放弃过期回复")?;
        Ok(Message {
            id,
            created_at: Local::now().format("%Y-%m-%d %H:%M:%S").to_string(),
            ..msg
        })
    }

    pub fn save_screen_reply(
        &self,
        conv: &Conversation,
        text: &str,
        tail: Option<i64>,
        require_current_empty: bool,
    ) -> Result<bool> {
        if text.trim().is_empty() || conv.is_group() {
            return Err("无效的屏幕感知消息".into());
        }
        let mut args = self.args(conv)?;
        args["content"] = json!(text);
        args["tail"] = json!(tail);
        args["require_current_empty"] = json!(require_current_empty);
        Ok(self.call("add_screen_assistant", &args)? == true)
    }

    pub fn edit_message(&self, conv: &Conversation, id: i64, text: &str) -> Result<()> {
        let mut msg = self.message(conv, id)?;
        msg.content = text.trim().to_owned();
        if msg.content.is_empty() && msg.attachments.is_empty() {
            return Err("消息不能为空".into());
        }
        let mut args = self.args(conv)?;
        args["message_id"] = json!(id);
        args["content"] = json!(self.stored_content(conv, &msg));
        if self.call(
            conv.op("update_message_content", "update_group_message_content"),
            &args,
        )? == true
        {
            Ok(())
        } else {
            Err("消息不存在或已删除".into())
        }
    }

    pub fn delete_message(&self, conv: &Conversation, id: i64) -> Result<()> {
        let mut args = self.args(conv)?;
        args["message_id"] = json!(id);
        let removed = self.call(conv.op("delete_message", "delete_group_message"), &args)?;
        self.release_attachments(&removed);
        Ok(())
    }

    pub fn delete_from(&self, conv: &Conversation, id: i64, include_selected: bool) -> Result<()> {
        self.message(conv, id)?;
        let mut args = self.args(conv)?;
        args["message_id"] = json!(id);
        args["include_selected"] = json!(include_selected);
        let removed = self.call(
            conv.op("delete_messages_from", "delete_group_messages_from"),
            &args,
        )?;
        self.release_attachments(&removed);
        Ok(())
    }
}
