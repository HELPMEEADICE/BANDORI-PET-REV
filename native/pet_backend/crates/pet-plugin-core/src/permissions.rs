use crate::CoreError;
use serde_json::Value;
use url::Url;

fn active(value: &Value) -> bool {
    match value {
        Value::Bool(b) => *b,
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
        Value::String(text) => !text.is_empty(),
        Value::Number(n) => n.as_f64() != Some(0.),
        Value::Null => false,
    }
}

/// Grant reductions cannot introduce new keys or list entries.
pub fn grant_subset(granted: &Value, declared: &Value) -> bool {
    if declared == true || granted == false || granted.is_null() {
        return true;
    }
    match granted {
        Value::Object(fields) => fields
            .iter()
            .all(|(name, v)| declared.get(name).is_some_and(|d| grant_subset(v, d))),
        Value::Array(items) => {
            items.is_empty()
                || declared.as_array().is_some_and(|allowed| {
                    let set: std::collections::HashSet<_> = allowed.iter().collect();
                    items.iter().all(|item| set.contains(item))
                })
        }
        _ => granted == declared,
    }
}

/// Read a single grant path without copying unrelated subtrees across the FFI.
pub trait GrantNode: Sized {
    fn object(&self) -> bool;
    fn field(&self, name: &str) -> Option<Self>;
    fn enabled(&self) -> bool;
    fn list(&self) -> bool;
    fn contains(&self, name: &str) -> bool;
    fn nonempty(&self) -> bool;
}

impl GrantNode for &Value {
    fn object(&self) -> bool {
        self.is_object()
    }
    fn field(&self, name: &str) -> Option<Self> {
        self.get(name)
    }
    fn enabled(&self) -> bool {
        self.as_bool() == Some(true)
    }
    fn list(&self) -> bool {
        self.is_array()
    }
    fn contains(&self, name: &str) -> bool {
        self.as_array().is_some_and(|a| a.iter().any(|v| v == name))
    }
    fn nonempty(&self) -> bool {
        active(self)
    }
}

pub fn permission_allowed(mut current: impl GrantNode, permission: &str) -> bool {
    if permission.is_empty() {
        return true;
    }
    if !current.object() {
        return false;
    }
    let mut path = permission.split('.').filter(|s| !s.is_empty());
    while let Some(part) = path.next() {
        if current.enabled() {
            return true;
        }
        if current.list() {
            return current.contains("*")
                || current.contains(part)
                || current.contains(
                    &std::iter::once(part)
                        .chain(path)
                        .collect::<Vec<_>>()
                        .join("."),
                );
        }
        if !current.object() {
            return false;
        }
        if current.field("*").is_some_and(|v| v.enabled()) {
            return true;
        }
        let Some(next) = current.field(part) else {
            return false;
        };
        current = next;
    }
    current.enabled() || ((current.list() || current.object()) && current.nonempty())
}

pub fn require_permission(
    plugin: &str,
    native: bool,
    grants: impl GrantNode,
    permission: &str,
) -> Result<(), CoreError> {
    if native || permission_allowed(grants, permission) {
        return Ok(());
    }
    Err(CoreError::new(
        "permission_denied",
        format!("Plugin {plugin} was not granted permission: {permission}"),
    ))
}

// Translate fnmatchcase syntax, never interpret a raw pattern as a regex.
fn event_matches(pattern: &str, event: &str) -> bool {
    if !pattern.contains(['*', '?', '[']) {
        return event == pattern;
    }
    if let Some(prefix) = pattern
        .strip_suffix('*')
        .filter(|s| !s.contains(['*', '?', '[']))
    {
        return event.starts_with(prefix);
    }
    let mut expression = String::from("(?s)\\A");
    let mut chars = pattern.chars().peekable();
    let mut no_closing_bracket = false;
    while let Some(ch) = chars.next() {
        match ch {
            '*' => expression.push_str(".*"),
            '?' => expression.push('.'),
            '[' if !no_closing_bracket => {
                let mut look = chars.clone();
                let negative = look.next_if_eq(&'!').is_some();
                let mut group = String::new();
                if look.next_if_eq(&']').is_some() {
                    group.push_str("\\]");
                }
                let mut closed = false;
                for c in look.by_ref() {
                    if c == ']' {
                        closed = true;
                        break;
                    }
                    if c == '-' && !group.ends_with('-') {
                        group.push(c);
                    } else {
                        group.push_str(&regex::escape(&c.to_string()));
                    }
                }
                if closed {
                    expression.push('[');
                    if negative {
                        expression.push('^');
                    }
                    expression.push_str(&group);
                    expression.push(']');
                    chars = look;
                } else {
                    // No more closing brackets exist. Do not rescan a long malformed tail.
                    no_closing_bracket = true;
                    expression.push_str("\\[");
                }
            }
            _ => expression.push_str(&regex::escape(&ch.to_string())),
        }
    }
    expression.push_str("\\z");
    regex::Regex::new(&expression).is_ok_and(|re| re.is_match(event))
}

pub fn require_event(
    plugin: &str,
    native: bool,
    grants: &Value,
    mode: &str,
    event: &str,
) -> Result<(), CoreError> {
    require_permission(plugin, native, grants, &format!("events.{mode}"))?;
    let events = &grants["events"];
    let value = if events.is_object() {
        &events[mode]
    } else {
        events
    };
    let allowed = native
        || match value {
            Value::Bool(b) => *b,
            Value::Array(patterns) => patterns
                .iter()
                .filter_map(Value::as_str)
                .any(|s| event_matches(s, event)),
            Value::Object(patterns) => patterns
                .iter()
                .any(|(p, enabled)| active(enabled) && event_matches(p, event)),
            _ => false,
        };
    if allowed {
        return Ok(());
    }
    Err(CoreError::new(
        "permission_denied",
        format!("Plugin {plugin} was not granted {mode} access to event: {event}"),
    ))
}

fn parse_url(value: &str) -> Option<Url> {
    let s = value.trim();
    if s.contains('\\') || s.chars().any(char::is_control) {
        return None;
    }
    let (_, tail) = s.split_once("://")?;
    if tail.starts_with('/') || tail.split(['/', '?', '#']).next()?.contains(['@', '%']) {
        return None;
    }
    let parsed = Url::parse(s).ok()?;
    (matches!(parsed.scheme(), "http" | "https") && parsed.has_host() && parsed.port() != Some(0))
        .then_some(parsed)
}

pub fn origin_matches(pattern: &str, url: &str) -> bool {
    let Some(actual) = parse_url(url) else {
        return false;
    };
    matches_origin(pattern, &actual)
}

fn matches_origin(pattern: &str, actual: &Url) -> bool {
    if pattern.trim() == "*" {
        return true;
    }
    let Some(expected) = parse_url(pattern) else {
        return false;
    };
    if actual.scheme() != expected.scheme()
        || actual.port_or_known_default() != expected.port_or_known_default()
    {
        return false;
    }
    let (Some(host), Some(want)) = (actual.host_str(), expected.host_str()) else {
        return false;
    };
    if let Some(suffix) = want
        .strip_prefix('*')
        .filter(|s| s.starts_with('.') && s.len() > 1)
    {
        return host.ends_with(suffix) && host.len() > suffix.len();
    }
    host == want
}

pub fn network_allowed(grants: &Value, url: &str) -> bool {
    let Some(actual) = parse_url(url) else {
        return false;
    };
    let network = &grants["network"];
    if network == true {
        return true;
    }
    network["origins"].as_array().is_some_and(|items| {
        items
            .iter()
            .filter_map(Value::as_str)
            .any(|p| matches_origin(p, &actual))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn permissions_and_reduction() {
        let grants =
            json!({"events":{"observe":["chat.*","pet.[ab]?"]},"config":["read","item.set"]});
        assert!(require_event("x", false, &grants, "observe", "chat.input").is_ok());
        assert!(require_event("x", false, &grants, "observe", "pet.b4").is_ok());
        assert!(require_event("x", false, &grants, "observe", "pet.c4").is_err());
        assert!(require_event("x", false, &grants, "intercept", "chat.input").is_err());
        assert!(require_event("x", true, &grants, "emit", "chat").is_ok());
        assert!(permission_allowed(&grants, "config.item.set"));
        assert!(!permission_allowed(&grants, "config.write"));
        assert!(grant_subset(&json!({"config":["read"]}), &grants));
        assert!(!grant_subset(&json!({"config":true}), &grants));
        assert!(!grant_subset(&json!({"config":["*"]}), &grants));
        assert!(require_permission("x", false, &json!({}), "config.read").is_err());
    }
    #[test]
    fn malformed_event_patterns_are_literal() {
        assert!(event_matches("x[[[", "x[[["));
        assert!(!event_matches("a[!123]", "a1"));
        assert!(event_matches("a[!123]", "ac"));
        assert!(event_matches("a[b-d]", "ad"));
    }
    #[test]
    fn origins() {
        let p = "https://*.example.com";
        assert!(origin_matches(p, "https://A.example.COM:443/path"));
        for url in [
            "http://a.example.com",
            "https://example.com",
            "https://a.example.com:123",
            "https://a.example.com.invalid",
            "https://a.example.com@localhost",
            "https://localhost\\@a.example.com",
            "https://localhost%2fa.example.com",
            "https://a.example.com:0",
        ] {
            assert!(!origin_matches(p, url), "{url}");
        }
        assert!(!origin_matches("*", "file:///tmp/a"));
        assert!(origin_matches("http://[::1]:8000", "http://[::1]:8000/ok"));
    }
}
