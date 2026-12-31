use crate::{string, Agent, Result};
use serde_json::{json, Value};
use std::sync::LazyLock;

static LANG: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!(concat!(env!("OUT_DIR"), "/ai-language.json")))
        .expect("build-time translation catalog")
});

pub fn translation(language: &str, key: &str) -> Option<&'static str> {
    let language = match language {
        "zh" | "zh-Hans" | "zh-Hans-CN" => "zh_CN",
        "zh-Hant" => "zh_TW",
        "ja_JP" => "ja",
        "ko_KR" => "ko",
        "en" => "en_US",
        tag => tag,
    };
    LANG[language][key]
        .as_str()
        .or_else(|| LANG["zh_CN"][key].as_str())
}

pub fn user_key(cfg: &Value) -> String {
    let role = string(&cfg["pov_role_character"]);
    if cfg["pov_mode"] == "role" && !role.is_empty() {
        return format!("__role__:{role}");
    }
    let active = string(&cfg["active_user_profile"]);
    if !active.is_empty()
        && cfg["user_profiles"]
            .as_array()
            .is_some_and(|rows| rows.iter().any(|v| string(&v["key"]) == active))
    {
        return active.to_owned();
    }
    let name = string(&cfg["user_name"]);
    if name.is_empty() {
        "__default__".into()
    } else {
        name.into()
    }
}

pub fn memory_context(db: &pet_db::Database, cfg: &Value, character: &str) -> Result<String> {
    let user = if cfg["pov_mode"] == "role" {
        string(&cfg["pov_role_character"])
    } else {
        string(&cfg["user_name"])
    };
    context_for_user(db, cfg, character, user)
}

impl Agent {
    /// Use the role's translated display name in prose. Storage is always
    /// scoped to the profile key, even when two roles have the same name.
    pub fn memory_context(
        &self,
        db: &pet_db::Database,
        cfg: &Value,
        character: &str,
    ) -> Result<String> {
        if cfg["pov_mode"] != "role" {
            return memory_context(db, cfg, character);
        }
        let role = self.display_name(string(&cfg["pov_role_character"]));
        context_for_user(db, cfg, character, role.as_deref().unwrap_or_default())
    }
}

fn context_for_user(
    db: &pet_db::Database,
    cfg: &Value,
    character: &str,
    user: &str,
) -> Result<String> {
    if character.is_empty() {
        return Ok(String::new());
    }
    let snapshot = db
        .call(
            "get_relationship_context",
            &json!({
                "character": character,
                "user_key": user_key(cfg),
                "global_character": "__global__",
                "limit": 8,
            }),
        )
        .map_err(|_| "无法读取关系与记忆")?;
    Ok(relationship(&snapshot, string(&cfg["language"]), user))
}

pub fn relationship(snapshot: &Value, language: &str, user: &str) -> String {
    let tr = |key: &str| translation(language, &format!("Relationship.{key}")).unwrap_or_default();
    let state = &snapshot["state"];
    let label = match state["affection"].as_i64().unwrap_or_default() {
        85.. => "very_close",
        70.. => "close",
        55.. => "familiar",
        40.. => "normal",
        25.. => "distant",
        _ => "tense",
    };
    let mood = string(&state["mood"]);
    let mood_label = tr(&format!("mood_{mood}"));
    let mut lines = vec![
        tr("context_title").to_owned(),
        tr("context_instruction").to_owned(),
        tr("context_object").replace(
            "{user_label}",
            if user.is_empty() {
                tr("default_user")
            } else {
                user
            },
        ),
        tr("context_relationship")
            .replace("{affection}", &state["affection"].to_string())
            .replace("{affection_label}", tr(&format!("affection_{label}")))
            .replace("{trust}", &state["trust"].to_string())
            .replace("{familiarity}", &state["familiarity"].to_string()),
        tr("context_mood")
            .replace(
                "{mood}",
                if mood_label.is_empty() {
                    mood
                } else {
                    mood_label
                },
            )
            .replace("{intensity}", &state["mood_intensity"].to_string()),
    ];
    let mut found = false;
    for (key, title) in [
        ("global_memories", "context_global_label"),
        ("memories", "context_memories_label"),
    ] {
        let Some(rows) = snapshot[key].as_array().filter(|rows| !rows.is_empty()) else {
            continue;
        };
        lines.push(tr(title).to_owned());
        found = true;
        for row in rows {
            let kind = string(&row["kind"]);
            let label = match tr(&format!("kind_{kind}")) {
                "" if kind == "favorite" => "收藏语句",
                "" => kind,
                l => l,
            };
            lines.push(format!("- {label}：{}", string(&row["content"])));
        }
    }
    if !found {
        lines.push(tr("context_memories_empty").to_owned());
    }
    lines.push(tr("context_instruction_footer").to_owned());
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_addressee_does_not_expose_the_database_key() {
        let tmp = tempfile::tempdir().unwrap();
        let db = pet_db::Database::open(&tmp.path().join("context.db")).unwrap();
        std::fs::write(
            tmp.path().join("outfit.json"),
            r#"{"characters":{"moca":{"display":"Moca"}}}"#,
        )
        .unwrap();
        let agent = Agent::new(tmp.path().into());
        for (mode, name, role, expected) in [
            ("off", " Yuki ", "moca", "Yuki"),
            ("off", "Jane", "moca", "Jane"),
            ("role", "Jane", "moca", "Moca"),
            ("role", "Jane", "unknown", "当前用户"),
            ("off", "", "moca", "当前用户"),
        ] {
            let cfg = json!({"language":"zh_CN","user_name":name,"active_user_profile":"profile-123",
                "user_profiles":[{"key":"profile-123"}],"pov_mode":mode,"pov_role_character":role});
            let text = agent.memory_context(&db, &cfg, "anon").unwrap();
            assert!(text.contains(expected));
            assert!(!text.contains("profile-123") && !text.contains("__role__"));
        }
    }
    #[test]
    fn sqlite_context_obeys_both_profile_and_character_scopes() {
        let tmp = tempfile::tempdir().unwrap();
        let db = pet_db::Database::open(&tmp.path().join("context.db")).unwrap();
        for (user, character, content) in [
            ("one", "a", "first-character"),
            ("one", "b", "different-character"),
            ("one", "__global__", "visible-global"),
            ("two", "__global__", "hidden-global"),
            ("two", "a", "hidden-specific"),
        ] {
            db.call(
                "add_character_memory",
                &json!({"user_key":user,"character":character,
                "content":content,"kind":"note","importance":50}),
            )
            .unwrap();
        }
        let cfg = json!({"user_name":"one","language":"zh_CN"});
        let context = memory_context(&db, &cfg, "a").unwrap();
        assert!(context.contains("first-character") && context.contains("visible-global"));
        assert!(!context.contains("different-character") && !context.contains("hidden-"));
        assert!(memory_context(&db, &cfg, "").unwrap().is_empty());
    }
    #[test]
    fn profile_fallback_and_role_are_isolated() {
        let mut cfg = json!({"active_user_profile":"id","user_name":"旧称","user_profiles":[{"key":"other"}]});
        assert_eq!(user_key(&cfg), "旧称");
        cfg["user_profiles"][0]["key"] = json!("id");
        assert_eq!(user_key(&cfg), "id");
        cfg["pov_mode"] = json!("role");
        cfg["pov_role_character"] = json!("r");
        assert_eq!(user_key(&cfg), "__role__:r");
    }
    #[test]
    fn localized_context_includes_all_scopes_and_no_template_fragments() {
        let v = json!({"state":{"affection":86,"trust":72,"familiarity":50,"mood":"calm","mood_intensity":22},
            "memories":[{"kind":"preference","content":"A"}],"global_memories":[{"kind":"favorite","content":"B"}]});
        for lang in LANG.as_object().unwrap().keys() {
            let s = relationship(&v, lang, "🐈");
            assert!(
                s.contains('🐈') && s.contains("86") && !s.contains('{'),
                "{lang} {s}"
            );
            assert!(s.find("：B").unwrap() < s.find("：A").unwrap());
        }
    }
}
