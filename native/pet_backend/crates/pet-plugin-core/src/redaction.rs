use serde_json::{json, Value};

const MARKER: &str = "__bandoripet_secret_value__";

pub fn is_sensitive_key(key: &str) -> bool {
    let lower = key.trim().to_lowercase().replace('-', "_");
    [
        "api_key",
        "access_key",
        "access_token",
        "auth_token",
        "authorization",
        "credential",
        "password",
        "private_key",
        "secret",
        "token",
    ]
    .iter()
    .any(|part| lower.contains(part))
}

pub fn redact_secrets(mut value: Value) -> Value {
    match &mut value {
        Value::Object(fields) => {
            for (key, item) in fields {
                *item = if is_sensitive_key(key) {
                    json!({(MARKER):true})
                } else {
                    redact_secrets(item.take())
                };
            }
        }
        Value::Array(items) => {
            for item in items {
                *item = redact_secrets(item.take());
            }
        }
        _ => {}
    }
    value
}

pub fn restore_secrets(mut candidate: Value, original: &Value) -> Value {
    if candidate[MARKER] == true {
        return original.clone();
    }
    match (&mut candidate, original) {
        (Value::Object(fields), Value::Object(source)) => {
            fields.retain(|key, _| !is_sensitive_key(key));
            for (key, item) in source {
                if is_sensitive_key(key) {
                    fields.insert(key.clone(), item.clone());
                } else if let Some(child) = fields.get_mut(key) {
                    *child = restore_secrets(child.take(), item);
                }
            }
        }
        (Value::Array(items), Value::Array(source)) => {
            for (index, item) in items.iter_mut().enumerate() {
                *item = restore_secrets(item.take(), source.get(index).unwrap_or(&Value::Null));
            }
        }
        _ => {}
    }
    candidate
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn redaction_survives_patch() {
        let original = json!({"data":[{"api-key":"hidden","label":"ok"}]});
        let mut visible = redact_secrets(original.clone());
        assert!(!visible.to_string().contains("hidden"));
        visible["data"][0]["api-key"] = json!("changed");
        visible["credential"] = json!("new");
        assert_eq!(restore_secrets(visible, &original), original);
    }
}
