//! Pet action tags and the shared non-stream response filter.
pub use pet_llm::split_thinking;
use regex::Regex;
use std::{collections::HashSet, sync::LazyLock};

static ACTIONS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[([^\]]+)\]").expect("action tag regex"));
static CLEAN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[[A-Za-z0-9_.-]+\]").expect("clean action tag regex"));

pub fn actions(text: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut result = vec![];
    for m in ACTIONS.captures_iter(text) {
        let token = m[1].trim();
        if !token.is_empty()
            && !token.eq_ignore_ascii_case("done")
            && token
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
            && seen.insert(token.to_owned())
        {
            result.push(token.to_owned());
        }
    }
    result
}
pub fn strip_actions(text: &str) -> String {
    CLEAN.replace_all(text, "").trim().to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn orphan_and_unclosed_tags_never_leak_thoughts_into_notifications() {
        assert_eq!(
            split_thinking("internal</analysis>visible<think x='y'>later", "first"),
            ("visible".into(), "first\n\nlater\n\ninternal".into())
        );
        assert_eq!(
            split_thinking("x<THINKING>one\n2</thinking>y", ""),
            ("xy".into(), "one\n2".into())
        );
        assert_eq!(
            actions("[wink]好[ wink ][DONE][a-b][连接][x.exp]"),
            ["wink", "a-b", "x.exp"]
        );
        assert_eq!(strip_actions("[smile]好 [DONE]"), "好");
    }
}
