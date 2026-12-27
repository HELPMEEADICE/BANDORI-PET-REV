use crate::{flag, string};
use chat_host::Args;
use chat_services::{ChatService, Conversation, Message};
use chat_ui::{
    avatars::avatar,
    slint::{Color, Image, ModelRc, SharedString, VecModel},
    ChatLine, ListEntry,
};
use serde_json::Value;
use std::{cell::RefCell, collections::HashMap, path::Path, rc::Rc};

pub fn model<T: 'static + Clone>(rows: Vec<T>) -> ModelRc<T> {
    ModelRc::new(VecModel::from(rows))
}
pub fn color(s: &str, default: u32) -> Color {
    let rgb = s
        .strip_prefix('#')
        .filter(|v| v.len() == 6)
        .and_then(|v| u32::from_str_radix(v, 16).ok())
        .unwrap_or(default);
    Color::from_argb_encoded(0xff000000 | rgb)
}
pub fn initial(s: &str) -> SharedString {
    s.chars()
        .next()
        .map(|c| c.to_uppercase().to_string())
        .unwrap_or_default()
        .into()
}
pub fn item(s: impl Into<SharedString>) -> ListEntry {
    ListEntry {
        title: s.into(),
        enabled: true,
        ..Default::default()
    }
}
pub fn file(v: &Value) -> ListEntry {
    let mut r = item(string(&v["name"]));
    if v["type"] == "image" {
        r.initials = "image".into();
        r.avatar = Image::load_from_path(Path::new(string(&v["path"]))).unwrap_or_default();
    } else {
        let ext = Path::new(string(&v["name"]))
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or_default();
        let major = string(&v["mime"])
            .split('/')
            .next()
            .unwrap_or_default()
            .trim();
        r.badge = if !ext.is_empty() {
            ext.to_uppercase().chars().take(12).collect::<String>()
        } else if !major.is_empty() {
            major.to_uppercase()
        } else {
            "FILE".into()
        }
        .into();
    }
    r.detail = string(&v["path"]).into();
    r
}
pub fn sources(m: &Message) -> Vec<&Value> {
    [
        "web_search_sources",
        "sources",
        "search_sources",
        "citations",
    ]
    .into_iter()
    .find_map(|k| m.tool_trace[k].as_array())
    .into_iter()
    .flatten()
    .collect()
}
#[derive(Clone)]
pub struct Labels(Rc<Value>);
impl Labels {
    pub fn new(base: &Path, cfg: &Value) -> Self {
        let locale = string(&cfg["language"]).replace('-', "_");
        let code = match locale.as_str() {
            "zh_TW" | "zh_HK" => "zh_TW",
            "en_US" | "en" => "en_US",
            "ja_JP" | "ja" => "ja",
            "ko_KR" | "ko" => "ko",
            "es" | "es_ES" => "es_ES",
            "fr" | "fr_FR" => "fr_FR",
            "pt" | "pt_PT" => "pt_PT",
            "de" | "de_DE" => "de_DE",
            "ru" | "ru_RU" => "ru_RU",
            _ => "zh_CN",
        };
        let mut dict: Value =
            serde_json::from_str(include_str!("../../../../../lang/zh_CN.json")).unwrap();
        if let Ok(bytes) = std::fs::read(base.join("lang").join(format!("{code}.json"))) {
            if let Ok(Value::Object(custom)) = serde_json::from_slice(&bytes) {
                dict.as_object_mut().unwrap().extend(custom);
            }
        }
        Self(Rc::new(dict))
    }
    pub fn get<'a>(&'a self, key: &'a str) -> &'a str {
        let full = if key.contains('.') {
            key.to_string()
        } else {
            format!("ChatWindow.{key}")
        };
        self.0[full].as_str().unwrap_or(key)
    }
}
// Use the persisted 64-bit identity rather than a row number, character or
// truncated Slint int. Each desktop has at most one unfinished reply.
pub fn speech_key(message: &Message, streaming: bool) -> SharedString {
    if streaming {
        "stream".into()
    } else if message.id > 0 {
        message.id.to_string().into()
    } else {
        SharedString::default()
    }
}

pub struct ViewData {
    pub args: Args,
    pub cfg: Value,
    pub lang: Labels,
    pub svc: ChatService,
    avatars: RefCell<HashMap<(String, bool, u32), Image>>,
    bands: Vec<(String, String, Vec<String>)>,
}
impl ViewData {
    pub fn new(args: Args, cfg: Value, svc: ChatService) -> Self {
        let lang = Labels::new(&args.base_dir, &cfg);
        let bands = Self::bands(&args, &cfg);
        Self {
            args,
            cfg,
            lang,
            svc,
            bands,
            avatars: RefCell::new(HashMap::new()),
        }
    }
    pub fn tr<'a>(&'a self, k: &'a str) -> &'a str {
        self.lang.get(k)
    }
    pub fn load_settings(&mut self) -> crate::Result {
        let cfg = crate::read_config(&self.args.config)?;
        self.bands = Self::bands(&self.args, &cfg);
        self.lang = Labels::new(&self.args.base_dir, &cfg);
        self.cfg = cfg;
        self.avatars.borrow_mut().clear();
        Ok(())
    }
    pub fn face(&self, c: &str, user: bool, n: u32) -> Image {
        self.avatars
            .borrow_mut()
            .entry((c.into(), user, n))
            .or_insert_with(|| {
                avatar(
                    &self.args.base_dir,
                    &self.args.data_dir,
                    &self.cfg,
                    c,
                    user,
                    n,
                )
            })
            .clone()
    }
    fn bands(args: &Args, cfg: &Value) -> Vec<(String, String, Vec<String>)> {
        let name = if flag(cfg, "revue_theme") {
            "revue_starlight_band.json"
        } else {
            "band.json"
        };
        let data = crate::read_config(&args.base_dir.join(name)).unwrap_or_default();
        data["bands"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|band| {
                (
                    string(&band["id"]).to_string(),
                    string(&band["display"]).to_string(),
                    band["characters"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                        .map(String::from)
                        .collect(),
                )
            })
            .collect()
    }
    pub fn picker_entries(&self) -> Vec<(String, String)> {
        let mut names = self.characters();
        let mut entries = vec![];
        for (_, title, characters) in &self.bands {
            let mut badge = title.clone();
            for c in characters {
                if let Some(i) = names.iter().position(|n| n == c) {
                    entries.push((names.remove(i), std::mem::take(&mut badge)));
                }
            }
        }
        let mut badge = self.tr("new_chat_picker_others").to_string();
        for c in names {
            entries.push((c, std::mem::take(&mut badge)))
        }
        entries
    }
    pub fn portrait(&self, c: &Conversation) -> Image {
        for character in &c.members {
            let image = self.face(character, false, 34);
            if image.size().width > 0 {
                return image;
            }
        }
        Image::default()
    }
    pub fn title(&self, c: &Conversation) -> String {
        let key = c.key();
        let custom = string(&self.cfg["chat_display_names"][&key]);
        if !custom.is_empty() {
            return custom.to_owned();
        }
        let names = c
            .members
            .iter()
            .map(|m| self.svc.display_name(m))
            .collect::<Vec<_>>()
            .join("、");
        if !c.is_group() {
            return names;
        }
        if let Ok(s) = self.svc.group_name(c) {
            if !s.is_empty() {
                return s;
            }
        }
        let name = self.tr(match c.members.len() {
            2 => "group_auto_duo",
            3 => "group_auto_trio",
            4 => "group_auto_quartet",
            _ => "group_auto_band",
        });
        let room = self
            .bands
            .iter()
            .find(|(id, _, members)| {
                id != "others" && c.members.iter().all(|m| members.contains(m))
            })
            .map(|(_, display, _)| self.tr("group_auto_band_room").replace("{band}", display))
            .unwrap_or_else(|| name.to_string());
        self.tr("group_default_name")
            .replace("{members}", &names)
            .replace("{name}", &room)
    }
    pub fn ready(&self) -> SharedString {
        self.tr(
            if ["llm_api_url", "llm_api_key", "llm_model_id"]
                .iter()
                .all(|k| !string(&self.cfg[k]).is_empty())
            {
                "ready"
            } else {
                "not_configured"
            },
        )
        .into()
    }
    pub fn line(&self, m: &Message, streaming: bool) -> ChatLine {
        let mine = m.role == "user";
        let name = if mine {
            self.tr("you")
        } else {
            self.svc.display_name(&m.character)
        };
        let color = if mine {
            color(string(&self.cfg["user_avatar_color"]), 0xe4004f)
        } else {
            color("", 0x6264a7)
        };
        ChatLine {
            mine,
            animate_entry: false,
            author: name.into(),
            initials: initial(name),
            color,
            avatar: self.face(&m.character, mine, 28),
            editing: false,
            reasoning_open: false,
            body: m.content.as_str().into(),
            time: m.created_at.get(11..16).unwrap_or("").into(),
            reasoning: m.reasoning.as_str().into(),
            streaming,
            speech_key: speech_key(m, streaming),
            files: model(m.attachments.iter().map(file).collect()),
            sources: model(
                sources(m)
                    .into_iter()
                    .map(|s| {
                        s["title"]
                            .as_str()
                            .unwrap_or_else(|| string(&s["url"]))
                            .into()
                    })
                    .collect(),
            ),
        }
    }
    pub fn characters(&self) -> Vec<String> {
        let mut names = self.args.group_characters.clone();
        for entry in self.cfg["models"].as_array().into_iter().flatten() {
            let name = string(&entry["character"]).to_string();
            if !name.is_empty() && !names.contains(&name) {
                names.push(name);
            }
        }
        let path = self.args.base_dir.join(if flag(&self.cfg, "revue_theme") {
            "revue_starlight_outfit.json"
        } else {
            "outfit.json"
        });
        if let Ok(bytes) = std::fs::read(path) {
            if let Ok(value) = serde_json::from_slice::<Value>(&bytes) {
                if let Some(all) = value["characters"].as_object() {
                    for name in all.keys() {
                        if !names.contains(name) {
                            names.push(name.clone())
                        }
                    }
                }
            }
        }
        names
    }
}
