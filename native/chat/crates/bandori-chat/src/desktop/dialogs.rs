use super::*;

pub(super) enum Dialog {
    None,
    Picker(Vec<(String, String)>, Vec<String>),
    History(Vec<Conversation>),
    Sidebar(Conversation),
    ChooseAvatar(Conversation, bool),
    Rename(Conversation),
    Background,
    Message(usize, String),
    Remove(i64, bool),
    Delete(Conversation, bool),
    Source(String, String),
    Attachment(String),
    Preview,
}
fn copy(value: &str) -> Result {
    arboard::Clipboard::new()
        .and_then(|mut c| c.set_text(value))
        .map_err(|e| e.to_string())
}
fn choose_image(title: &str) -> Option<std::path::PathBuf> {
    rfd::FileDialog::new()
        .set_title(title)
        .add_filter("Images", &["png", "jpg", "jpeg", "webp"])
        .pick_file()
}
impl Desktop {
    pub(super) fn dismiss(&mut self) {
        self.popup_generation = self.popup_generation.wrapping_add(1);
        if let Some(popup) = self.popup.take() {
            let _ = popup.hide();
        }
        self.dialog = Dialog::None;
        self.ui.set_suggestions(model(vec![]));
        self.ui.set_popup("".into());
        self.ui.set_edit_value("".into());
        self.ui.set_choices(model(vec![]));
        self.ui.set_preview(Image::default());
        self.avatar_click = None;
        if self.visible {
            self.ui.invoke_focus_editor()
        }
    }
    fn open(
        &mut self,
        dialog: Dialog,
        kind: &str,
        key: &str,
        items: Vec<ListEntry>,
        value: Option<String>,
        confirm: &str,
    ) {
        self.dismiss();
        self.dialog = dialog;
        self.ui.set_popup_kind(kind.into());
        self.ui.set_editing(value.is_some());
        self.ui.set_edit_value(value.unwrap_or_default().into());
        self.ui.set_confirm(self.view.tr(confirm).into());
        self.ui.set_choices(model(items));
        let title = self.view.tr(key).to_owned();
        // Wayland compositors place top-level windows themselves. Keep menus
        // inside the parent so the click and menu share one coordinate space.
        if crate::uses_wayland() {
            let (x, y) = self.cursor.get();
            let scale = self.ui.window().scale_factor();
            self.ui.set_menu_x(x as f32 / scale);
            self.ui.set_menu_y(y as f32 / scale);
        } else if matches!(
            kind,
            "picker" | "history" | "message-menu" | "sidebar-menu" | "source"
        ) && self.show_popup(kind, &title, Image::default()).is_ok()
        {
            return;
        }
        self.ui.set_popup(title.into());
    }
    fn labels(&self, keys: &[&str]) -> Vec<ListEntry> {
        keys.iter().map(|s| item(self.view.tr(s))).collect()
    }
    fn has_avatar(&self, c: &Conversation) -> bool {
        !string(&self.view.cfg["chat_avatar_paths"][&c.members[0]]).is_empty()
    }
    fn rename(&mut self, c: Conversation) {
        let key = if c.is_group() {
            "rename_group_title"
        } else {
            "rename_private_title"
        };
        let name = self.view.title(&c);
        self.open(
            Dialog::Rename(c),
            "rename",
            key,
            vec![],
            Some(name),
            "rename_group_save",
        );
    }
    pub(super) fn history(&mut self) -> Result {
        self.idle()?;
        let history = self.view.svc.conversations(&self.active.members)?;
        let mut rows = self.labels(&[
            "avatar_change",
            "avatar_reset",
            if self.active.is_group() {
                "rename_group"
            } else {
                "rename_private"
            },
            "new_conversation",
        ]);
        rows[1].enabled = self.has_avatar(&self.active);
        rows.extend(history.iter().map(|c| ListEntry {
            selected: c.id == self.active.id,
            badge: "×".into(),
            detail: c.updated_at.as_str().into(),
            ..item(if c.title.is_empty() {
                self.view.tr("empty_conv")
            } else {
                &c.title
            })
        }));
        self.open(
            Dialog::History(history),
            "history",
            "history_title",
            rows,
            None,
            "",
        );
        Ok(())
    }
    fn picker(&mut self, names: Vec<(String, String)>, selected: Vec<String>) {
        let rows = names
            .iter()
            .map(|(c, badge)| {
                let name = self.view.svc.display_name(c);
                ListEntry {
                    badge: badge.as_str().into(),
                    detail: c.as_str().into(),
                    avatar: self.view.face(c, false, 28),
                    initials: initial(name),
                    selected: selected.contains(c),
                    ..item(name)
                }
            })
            .collect();
        let confirm = match selected.len() {
            0 => "",
            1 => "open_private_chat",
            _ => "open_group_chat",
        };
        self.open(
            Dialog::Picker(names, selected),
            "picker",
            "new_chat_picker_title",
            rows,
            None,
            confirm,
        );
    }
    fn save(&mut self, patch: Value) -> Result {
        self.view.svc.update_preferences(&patch)?;
        self.view.load_settings()?;
        self.sidebar()
    }
    fn change_avatar(&mut self, c: Conversation, reset: bool) -> Result {
        let mut avatars = self.view.cfg["chat_avatar_paths"].clone();
        if !avatars.is_object() {
            avatars = json!({})
        }
        if reset {
            avatars.as_object_mut().unwrap().remove(&c.members[0]);
        } else if let Some(path) = choose_image(self.view.tr("avatar_choose_title")) {
            image::open(&path).map_err(|e| e.to_string())?;
            let entry = self.view.svc.import_attachment(&path)?;
            avatars[&c.members[0]] = entry["path"].clone();
        } else {
            return Ok(());
        }
        self.save(json!({"chat_avatar_paths":avatars}))?;
        self.reload(self.messages.len().max(PAGE_SIZE))
    }
    fn ask_delete(&mut self, c: Conversation, all: bool) {
        let label = if all { "delete_chat" } else { "delete_conv" };
        let title = if all || c.title.is_empty() {
            self.view.title(&c)
        } else {
            c.title.clone()
        };
        self.open(
            Dialog::Delete(c, all),
            "delete",
            label,
            vec![item(title)],
            None,
            label,
        );
    }
    fn delete(&mut self, c: Conversation, all: bool) -> Result {
        self.idle()?;
        if all && c.is_group() {
            self.view.svc.delete_group(&c)?
        } else if all {
            for conv in self.view.svc.conversations(&c.members)? {
                self.view.svc.delete_conversation(&conv)?;
            }
        } else {
            self.view.svc.delete_conversation(&c)?
        }
        if self.active.key() == c.key() && (all || self.active.id == c.id) {
            let members = if all && c.is_group() {
                vec![c.members[0].clone()]
            } else {
                c.members
            };
            self.ui.set_draft("".into());
            self.files.clear();
            self.switch(latest(&self.view.svc, &members)?)?;
        }
        self.sidebar()
    }
    fn change_pin(&mut self, c: &Conversation) -> Result {
        let mut list = self.view.cfg["pinned_chat_keys"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        let key = json!(c.key());
        if list.contains(&key) {
            list.retain(|v| v != &key)
        } else {
            list.push(key)
        }
        self.save(json!({"pinned_chat_keys":list}))
    }
    fn choice(&mut self, i: usize, remove: bool) -> Result {
        if matches!(self.dialog, Dialog::Message(..) | Dialog::Sidebar(_))
            && !self
                .ui
                .get_choices()
                .row_data(i)
                .is_some_and(|row| row.enabled)
        {
            return Ok(());
        }
        let d = std::mem::replace(&mut self.dialog, Dialog::None);
        self.dismiss();
        match d {
            Dialog::History(convs) => match i {
                0 | 1 => self.change_avatar(self.active.clone(), i == 1)?,
                2 => self.rename(self.active.clone()),
                3 => self.new_conversation()?,
                _ => {
                    if let Some(c) = convs.get(i - 4) {
                        if remove {
                            self.ask_delete(c.clone(), false)
                        } else {
                            self.switch(c.clone())?
                        }
                    }
                }
            },
            Dialog::ChooseAvatar(c, reset) => {
                if let Some(name) = c.members.get(i) {
                    let who = Conversation {
                        members: vec![name.clone()],
                        ..Default::default()
                    };
                    if !reset || self.has_avatar(&who) {
                        self.change_avatar(who, reset)?
                    }
                }
            }
            Dialog::Sidebar(c) => match i {
                0 => self.rename(c),
                1 | 2 if c.is_group() => {
                    let rows = c
                        .members
                        .iter()
                        .map(|m| {
                            let name = self.view.svc.display_name(m);
                            ListEntry {
                                initials: initial(name),
                                avatar: self.view.face(m, false, 34),
                                enabled: i == 1
                                    || !string(&self.view.cfg["chat_avatar_paths"][m]).is_empty(),
                                ..item(name)
                            }
                        })
                        .collect();
                    self.open(
                        Dialog::ChooseAvatar(c, i == 2),
                        "members",
                        if i == 1 {
                            "avatar_change_menu"
                        } else {
                            "avatar_reset_menu"
                        },
                        rows,
                        None,
                        "",
                    );
                }
                1 | 2 => self.change_avatar(c, i == 2)?,
                3 => self.change_pin(&c)?,
                4 => self.ask_delete(c, true),
                _ => {}
            },
            Dialog::Picker(names, mut selected) => {
                if let Some((c, _)) = names.get(i) {
                    if selected.contains(c) {
                        selected.retain(|s| s != c)
                    } else {
                        selected.push(c.clone())
                    }
                }
                self.picker(names, selected);
            }
            Dialog::Message(index, selection) => {
                if i == 0 {
                    if !selection.is_empty() {
                        return copy(&selection);
                    }
                    // An in-progress reply already has a visible row but no
                    // persisted message yet. Copy its currently displayed text.
                    if let Some(row) = self.rows.row_data(index) {
                        return copy(&row.body);
                    }
                    return Ok(());
                }
                let Some(m) = self.messages.get(index) else {
                    return Ok(());
                };
                self.idle()?;
                if m.id == 0 {
                    return Ok(());
                }
                match i {
                    1 => {
                        for j in 0..self.rows.row_count() {
                            if let Some(mut row) = self.rows.row_data(j) {
                                if row.editing || j == index {
                                    row.editing = j == index;
                                    self.rows.set_row_data(j, row);
                                }
                            }
                        }
                    }
                    2 | 3 => {
                        let key = if i == 2 {
                            "message_delete"
                        } else {
                            "message_rollback"
                        };
                        self.open(
                            Dialog::Remove(m.id, i == 3),
                            "delete",
                            key,
                            vec![item(m.content.clone())],
                            None,
                            key,
                        );
                    }
                    4 => {
                        let id = self.messages[..=index]
                            .iter()
                            .rev()
                            .find(|m| m.role == "user")
                            .ok_or("找不到用户消息")?
                            .id;
                        let job = self.desktop_service().retry(&self.active, id);
                        self.start(job, None, false)
                    }
                    _ => {}
                }
            }
            Dialog::Source(title, url) => match i {
                0 if url.starts_with("https://") || url.starts_with("http://") => {
                    webbrowser::open(&url).map_err(|e| e.to_string())?
                }
                1 => copy(&url)?,
                2 => copy(&format!("{title}\n{url}"))?,
                _ => {}
            },
            Dialog::Attachment(path) => {
                if i == 0 {
                    copy(&path)?
                } else if let Some(dir) = Path::new(&path).parent() {
                    reveal(dir)?
                }
            }

            _ => {}
        }
        Ok(())
    }
    fn confirm(&mut self, text: &str) -> Result {
        self.idle()?;
        let d = std::mem::replace(&mut self.dialog, Dialog::None);
        self.dismiss();
        match d {
            Dialog::Picker(_, members) if !members.is_empty() => {
                self.switch(latest(&self.view.svc, &members)?)?
            }
            Dialog::Rename(c) if c.is_group() => {
                self.view.svc.rename_group(&c, text)?;
                self.sidebar()?;
            }
            Dialog::Rename(c) => {
                let mut map = self.view.cfg["chat_display_names"].clone();
                if !map.is_object() {
                    map = json!({})
                }
                if text.trim().is_empty() {
                    map.as_object_mut().unwrap().remove(&c.key());
                } else {
                    map[c.key()] = json!(text.trim())
                }
                self.save(json!({"chat_display_names":map}))?;
            }
            Dialog::Delete(c, all) => self.delete(c, all)?,
            Dialog::Background => {
                self.view.svc.set_background(&self.active, text)?;
                self.ui.set_status(
                    self.view
                        .tr(if text.trim().is_empty() {
                            "temporary_background_disabled"
                        } else {
                            "temporary_background_enabled"
                        })
                        .into(),
                );
            }

            Dialog::Remove(id, rollback) => {
                if !self.messages.iter().any(|m| m.id == id && m.id > 0) {
                    return Err("消息不存在".into());
                }
                if rollback {
                    self.view.svc.delete_from(&self.active, id, true)?
                } else {
                    self.view.svc.delete_message(&self.active, id)?
                }
                self.publish_history();
                self.history_pending = true;
            }
            _ => {}
        }
        Ok(())
    }
    fn edit(&mut self, i: usize, text: &str) -> Result {
        self.idle()?;
        let m = self.messages.get(i).ok_or("消息不存在")?;
        if text.trim().is_empty() {
            return Err(self.view.tr("message_edit_empty").into());
        }
        if m.role == "user" {
            let id = m.id;
            let job = self
                .desktop_service()
                .edit_and_retry(&self.active, id, text.into());
            self.start(job, None, false)
        } else {
            self.view.svc.edit_message(&self.active, m.id, text)?;
            self.publish_history();
            self.history_pending = true;
        }
        Ok(())
    }
    fn new_conversation(&mut self) -> Result {
        self.idle()?;
        self.switch(self.view.svc.new_conversation(&self.active.members)?)
    }
    pub(super) fn poke(&mut self, c: &str) -> Result {
        self.send(
            Draft {
                body: format!("（你戳了戳 {}）", self.view.svc.display_name(c)),
                ..Default::default()
            },
            Submission::External,
        )
    }
    fn attach(&mut self, path: &Path) -> Result {
        self.files.push(self.view.svc.import_attachment(path)?);
        self.show_files(self.files.len() - 1);
        Ok(())
    }
    fn paste_image(&mut self) -> Result {
        let Ok(mut cb) = arboard::Clipboard::new() else {
            return Ok(());
        };
        if cb.get_text().is_ok_and(|s| !s.is_empty()) {
            return Ok(());
        }
        let Ok(picture) = cb.get_image() else {
            return Ok(());
        };
        let dir = self.view.args.data_dir.join("chat_attachments");
        std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
        let path = dir.join(format!(
            "paste-{}-{}.png",
            std::process::id(),
            chrono::Utc::now().timestamp_micros()
        ));
        image::save_buffer(
            &path,
            &picture.bytes,
            picture.width as u32,
            picture.height as u32,
            image::ColorType::Rgba8,
        )
        .map_err(|e| e.to_string())?;
        let result = self.attach(&path);
        let _ = std::fs::remove_file(path);
        result
    }
    fn attachment(&mut self, i: usize, j: usize) -> Result {
        let Some(f) = self.messages.get(i).and_then(|m| m.attachments.get(j)) else {
            return Ok(());
        };
        let path = Path::new(string(&f["path"]))
            .canonicalize()
            .map_err(|e| e.to_string())?;
        let root = self
            .view
            .args
            .db
            .parent()
            .ok_or("无效附件目录")?
            .join("chat_attachments")
            .canonicalize()
            .map_err(|e| e.to_string())?;
        if !path.starts_with(root) {
            return Err("附件不在聊天附件目录内".into());
        }
        if f["type"] == "image" {
            let img = Image::load_from_path(&path).map_err(|_| "无法加载图片")?;
            self.open(
                Dialog::Preview,
                "preview",
                "attachment_preview",
                vec![],
                None,
                "",
            );
            if self
                .show_popup("preview", &self.ui.get_popup(), img.clone())
                .is_ok()
            {
                self.ui.set_popup("".into())
            } else {
                self.ui.set_preview(img)
            }
        } else {
            let rows = self.labels(&["attachment_copy_path", "attachment_show_in_folder"]);
            self.open(
                Dialog::Attachment(path.to_string_lossy().into_owned()),
                "source",
                "attachment_open",
                rows,
                None,
                "",
            );
        }
        Ok(())
    }
    pub(super) fn action(&mut self, kind: &str, index: i32, text: &str) -> Result {
        let i = index.max(0) as usize;
        match kind {
            "drag" | "resize" => crate::move_window(self.ui.window(), kind == "resize"),
            "close" => self.close(false)?,
            "focus" => self.focused = index == 1,
            "theme" => self.theme(),
            "pin" => {
                self.ui.set_pinned(!self.ui.get_pinned());
                self.save(json!({"chat_window_always_on_top":self.ui.get_pinned()}))?
            }
            "collapse" => {
                let w = self.ui.window();
                let old = self.ui.get_collapsed();
                self.saved_sizes[old as usize] = w.size().to_logical(w.scale_factor());
                self.ui.set_collapsed(!old);
                w.set_size(self.saved_sizes[(!old) as usize]);
                self.save(json!({"group_chat_sidebar_collapsed":!old}))?;
            }
            "ratio" => self.save(json!({"group_chat_sidebar_ratio":self.ui.get_ratio()}))?,
            "send" if self.dictation.is_none() => self.send(
                Draft {
                    body: text.into(),
                    attachments: self.files.clone(),
                },
                Submission::Editor,
            )?,
            "stop" => self.stop(),
            "voice" => self.voice(),
            "voice-cancel" => self.cancel_dictation(),
            "avatar" => self.avatar_click = Some(Instant::now() + Duration::from_millis(300)),
            "poke" => {
                self.avatar_click = None;
                let c = if index >= 0 {
                    self.messages
                        .get(i)
                        .filter(|m| m.role != "user")
                        .map(|m| m.character.clone())
                } else {
                    Some(self.active.members[0].clone())
                };
                if let Some(c) = c {
                    self.poke(&c)?
                }
            }
            "new" => self.new_conversation()?,
            "select" | "sidebar-menu" => {
                if let Some(Some(c)) = self.sidebar.get(i).cloned() {
                    self.idle()?;
                    if kind == "select" {
                        if c.key() != self.active.key() {
                            self.switch(c)?
                        }
                    } else {
                        let pinned = self.view.cfg["pinned_chat_keys"]
                            .as_array()
                            .is_some_and(|p| p.contains(&json!(c.key())));
                        let mut rows = self.labels(&[
                            if c.is_group() {
                                "rename_group"
                            } else {
                                "rename_private"
                            },
                            if c.is_group() {
                                "avatar_change_menu"
                            } else {
                                "avatar_change"
                            },
                            if c.is_group() {
                                "avatar_reset_menu"
                            } else {
                                "avatar_reset"
                            },
                            if pinned { "unpin_chat" } else { "pin_chat" },
                            "delete_chat",
                        ]);
                        rows[2].enabled = c.is_group() || self.has_avatar(&c);
                        rows[3].pinned = pinned;
                        self.open(
                            Dialog::Sidebar(c),
                            "sidebar-menu",
                            "chat_list",
                            rows,
                            None,
                            "",
                        );
                    }
                }
            }
            "picker" => {
                self.idle()?;
                self.picker(self.view.picker_entries(), vec![])
            }
            "background" => {
                self.idle()?;
                let value = self.view.svc.background(&self.active)?;
                self.open(
                    Dialog::Background,
                    "background",
                    "temporary_background_title",
                    vec![],
                    Some(value),
                    "temporary_background_save",
                );
            }
            "popup-close" if index == self.popup_generation => self.dismiss(),
            "dismiss" => self.dismiss(),
            "choice" | "remove" => self.choice(i, kind == "remove")?,
            "confirm" => self.confirm(text)?,
            "edit-commit" => self.edit(i, text)?,
            "edit-cancel" => {
                if let Some(mut line) = self.rows.row_data(i) {
                    line.editing = false;
                    self.rows.set_row_data(i, line)
                }
            }
            "message-menu" => {
                let Some(line) = self.rows.row_data(i) else {
                    return Ok(());
                };
                let mut rows = self.labels(&[
                    "Common.copy",
                    "message_edit",
                    "message_delete",
                    "message_rollback",
                    "message_regenerate",
                ]);
                rows[0].enabled = !line.body.is_empty();
                let editable =
                    self.reply.is_none() && self.messages.get(i).is_some_and(|m| m.id > 0);
                for command in &mut rows[1..] {
                    command.enabled = editable;
                }
                rows[4].enabled = editable && self.messages[..=i].iter().any(|m| m.role == "user");
                self.open(
                    Dialog::Message(i, text.to_owned()),
                    "message-menu",
                    "message_edit",
                    rows,
                    None,
                    "",
                );
            }
            "source" => {
                if let Some(m) = self.messages.get(i) {
                    if let Some(src) = sources(m).get(text.parse::<usize>().unwrap_or_default()) {
                        let url = string(&src["url"]).to_owned();
                        let title = string(&src["title"]).to_owned();
                        let mut rows =
                            self.labels(&["open_link", "copy_link", "copy_link_with_title"]);
                        if !title.trim().is_empty() {
                            rows[0].title = title.as_str().into()
                        }
                        rows[0].detail = url.as_str().into();
                        self.open(
                            Dialog::Source(title, url),
                            "source",
                            "open_link",
                            rows,
                            None,
                            "",
                        );
                    }
                }
            }
            "preview" => self.attachment(i, text.parse().unwrap_or_default())?,
            "attach" => {
                if let Some(files) = rfd::FileDialog::new()
                    .set_title(self.view.tr("attach_file_title"))
                    .pick_files()
                {
                    for f in files {
                        self.attach(&f)?
                    }
                }
            }
            "detach" if i < self.files.len() => {
                self.files.remove(i);
                self.update_files();
            }
            "hover" => self.ui.set_drop_active(index != 0),
            "drop-images" => {
                self.ui.set_drop_active(false);
                self.queue_images(text.lines().map(str::to_owned).collect());
            }
            "drop" => {
                self.ui.set_drop_active(false);
                self.attach(Path::new(text))?
            }
            "paste" => self.paste_image()?,
            "plugin" => {
                if let Some(p) = self.plugins.get(i) {
                    self.host.plugin_action(
                        string(&p["plugin_id"]),
                        string(&p["id"]),
                        &self.active.members[0],
                    )?;
                }
            }
            "draft" => {
                let mut matches = vec![];
                if let Some(rest) = text.strip_prefix(['@', '/']) {
                    let prefix = &text[..1];
                    for command in [
                        "记忆",
                        "记住",
                        "忘记",
                        "好感度",
                        "当前心情",
                        "auto",
                        "stop",
                        "联网",
                        "系统提示",
                        "思维链",
                        "令牌用量",
                        "闹钟",
                        "番茄钟",
                    ] {
                        if command.starts_with(rest) && command != rest {
                            matches.push(format!("{prefix}{command}").into());
                        }
                    }
                }
                self.ui.set_suggestions(model(matches));
            }
            "complete" => {
                let draft = format!("{text} ");
                self.ui.set_suggestions(model(vec![]));
                self.ui.set_draft(draft.as_str().into());
                self.ui.invoke_place_cursor(draft.len() as i32);
            }
            _ => {}
        }
        Ok(())
    }
}
fn reveal(dir: &Path) -> Result {
    let command = if cfg!(windows) {
        "explorer.exe"
    } else if cfg!(target_os = "macos") {
        "open"
    } else {
        "xdg-open"
    };
    std::process::Command::new(command)
        .arg(dir)
        .spawn()
        .map(drop)
        .map_err(|e| e.to_string())
}
