use serde_json::Value;

/// The configuration contract uses an absent or empty list for "all tools".
/// Invalid input must not collapse into that representation when a native
/// connector is forwarded to a provider, or when local tools are discovered.
pub fn tool_scope(value: Option<&Value>) -> Option<Vec<&str>> {
    match value {
        None => Some(Vec::new()),
        Some(Value::Array(names)) => names
            .iter()
            .map(|item| item.as_str().map(str::trim).filter(|s| !s.is_empty()))
            .collect(),
        Some(Value::String(names)) if names.trim().is_empty() => Some(Vec::new()),
        Some(Value::String(names)) => {
            let entries: Vec<_> = names
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .collect();
            (!entries.is_empty()).then_some(entries)
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn malformed_restrictions_never_become_an_unrestricted_grant() {
        assert_eq!(tool_scope(None), Some(vec![]));
        for empty in [json!([]), json!(" ")] {
            assert_eq!(tool_scope(Some(&empty)), Some(vec![]));
        }
        for valid in [json!(["read", " write "]), json!("read, write")] {
            assert_eq!(tool_scope(Some(&valid)), Some(vec!["read", "write"]));
        }
        for invalid in [
            json!(null),
            json!(7),
            json!({}),
            json!([false]),
            json!([1, "read"]),
            json!([" "]),
            json!(" , , "),
        ] {
            assert_eq!(tool_scope(Some(&invalid)), None);
        }
    }
}
