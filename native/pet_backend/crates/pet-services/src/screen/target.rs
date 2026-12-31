use super::{Code, Result};
use crate::{context::text, schedule};
use serde_json::Value;

const ROUTE: &[&str] = &[
    "screen_awareness_enabled",
    "screen_awareness_model_mode",
    "screen_awareness_character_mode",
    "screen_awareness_character",
    "screen_awareness_display_mode",
    "screen_awareness_max_screenshot_width",
    "screen_awareness_include_window_title",
    "screen_awareness_include_process_name",
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "pov_mode",
    "pov_role_character",
    "pov_custom_prompt",
    "active_user_profile",
    "user_name",
];
const AUX: &[&str] = &["llm_aux_api_url", "llm_aux_api_key", "llm_aux_model_id"];

pub(crate) fn same_route(before: &Value, after: &Value) -> bool {
    ROUTE.iter().all(|&k| before[k] == after[k])
        && (before["screen_awareness_model_mode"] != "aux"
            || AUX.iter().all(|&k| before[k] == after[k]))
}

fn rows(v: &Value) -> impl Iterator<Item = &Value> {
    v.as_array().into_iter().flatten()
}

fn visible(pet: &Value) -> bool {
    let pos = &pet["position"];
    pet["visible"] == true
        && !text(&pet["instance"]).is_empty()
        && pet["instance"] == pos["instance"]
        && ["w", "h"]
            .iter()
            .all(|&k| pos[k].as_f64().is_some_and(|v| v > 0.))
}

fn instance<'a>(facts: &'a Value, character: &str) -> Option<&'a str> {
    rows(&facts["pets"])
        .find(|pet| pet["character"] == character && visible(pet))
        .and_then(|p| p["instance"].as_str())
}

pub(super) struct Target {
    pub character: String,
    pub instance: Option<String>,
    pub system: bool,
}

impl Target {
    pub fn select(cfg: &Value, facts: &Value) -> Self {
        let system = cfg["screen_awareness_display_mode"] == "system";
        let character = match text(&cfg["screen_awareness_character_mode"]) {
            "fixed" => text(&cfg["screen_awareness_character"]),
            "default" => schedule::selected(cfg, ""),
            _ => {
                let choices = rows(if system {
                    &cfg["models"]
                } else {
                    &facts["pets"]
                })
                .filter(|p| system || visible(p))
                .map(|p| text(&p["character"]))
                .filter(|c| !c.is_empty())
                .collect::<Vec<_>>();
                let random = getrandom::u32().unwrap_or_default() as usize;
                choices
                    .get(random % choices.len().max(1))
                    .copied()
                    .unwrap_or_else(|| {
                        if system {
                            schedule::selected(cfg, "")
                        } else {
                            ""
                        }
                    })
            }
        };
        let instance = if system {
            None
        } else {
            instance(facts, character).map(str::to_owned)
        };
        Self {
            system,
            character: character.to_owned(),
            instance,
        }
    }

    /// Both the process generation and position producer must match. A model
    /// replacement can reuse the same character while changing the instance.
    pub fn check(&self, cfg: &Value, facts: &Value, voice_busy: bool) -> Result<()> {
        let character = self.character.as_str();
        if character.is_empty() {
            return Err("target");
        }
        if self.system {
            if !rows(&facts["characters"]).any(|v| v == character) {
                return Err("target");
            }
            let valid = match text(&cfg["screen_awareness_character_mode"]) {
                "fixed" => cfg["screen_awareness_character"] == character,
                "default" => schedule::selected(cfg, "") == character,
                _ => {
                    schedule::selected(cfg, "") == character
                        || rows(&cfg["models"]).any(|p| p["character"] == character)
                }
            };
            if !valid {
                return Err("target");
            }
            if facts["notification_available"] != true {
                return Err("notification_unavailable");
            }
        } else if self.instance.is_none() || instance(facts, character) != self.instance.as_deref()
        {
            return Err("target");
        }
        if voice_busy
            || facts["screen_busy"] == true
            || facts["chat_busy"] == true
            || rows(&facts["pets"]).any(|p| p["pressed"] == true)
        {
            return Err("busy");
        }
        Ok(())
    }
}

pub(super) fn configured(cfg: &Value) -> Result<()> {
    if cfg["screen_awareness_enabled"] != true {
        return Err("disabled");
    }
    // An auxiliary model may inherit the main URL and key.
    if ["llm_api_url", "llm_api_key", "llm_model_id"]
        .iter()
        .any(|&key| text(&cfg[key]).is_empty())
        || (cfg["screen_awareness_model_mode"] == "aux"
            && text(&cfg["llm_aux_model_id"]).is_empty())
    {
        return Err("config");
    }
    Ok(())
}

pub(super) fn result_code(code: &str) -> Code {
    match code {
        "presented" => "presented",
        "history_failed" => "history_failed",
        "changed" => "changed",
        "target" => "target",
        "timeout" => "timeout",
        "cancelled" => "cancelled",
        "busy" => "busy",
        _ => "presentation_failed",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn selects_the_visible_generation_and_refuses_replacement() {
        let mut facts = json!({"pets":[{"visible":true,"instance":"a","character":"one","position":{"instance":"a","w":2,"h":3}},
            {"visible":false,"instance":"b","character":"two"}]});
        let target = Target::select(&Value::Null, &facts);
        assert_eq!(target.character, "one");
        assert_eq!(target.check(&Value::Null, &facts, false), Ok(()));
        facts["pets"][1]["pressed"] = json!(true);
        assert_eq!(target.check(&Value::Null, &facts, false), Err("busy"));
        facts["pets"][1]["pressed"] = json!(false);
        facts["pets"][0]["instance"] = json!("new");
        assert_eq!(target.check(&Value::Null, &facts, false), Err("target"));
        facts["pets"][0]["position"]["instance"] = json!("new");
        assert_eq!(target.check(&Value::Null, &facts, false), Err("target"));
    }
    #[test]
    fn opted_in_identity_and_route_must_survive_recheck() {
        let a = json!({"screen_awareness_enabled":true,"llm_api_url":"localhost","llm_api_key":"test",
            "llm_model_id":"v","screen_awareness_display_mode":"system","character":"sample"});
        assert_eq!(configured(&a), Ok(()));
        let mut b = a.clone();
        b["llm_aux_model_id"] = json!("new");
        assert!(same_route(&a, &b));
        b["screen_awareness_model_mode"] = json!("aux");
        assert!(!same_route(&a, &b));
        assert_eq!(configured(&b), Ok(()));
        let mut facts = json!({"characters":["sample"]});
        let target = Target::select(&a, &facts);
        assert_eq!(
            target.check(&a, &facts, false),
            Err("notification_unavailable")
        );
        facts["notification_available"] = json!(true);
        assert_eq!(target.check(&a, &facts, false), Ok(()));
        facts["characters"] = json!([]);
        assert_eq!(target.check(&a, &facts, false), Err("target"));
    }
}
