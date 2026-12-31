//! Non-stream reply normalization. Preserve explicitly supplied reasoning and
//! remove embedded reasoning even if the provider leaves the opening tag out.
use regex::Regex;
use std::{collections::HashSet, sync::LazyLock};

static REASONING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?is)<\s*(?:think(?:ing)?|reasoning|analysis)\b[^>]*>(.*?)<\s*/\s*(?:think(?:ing)?|reasoning|analysis)\s*>").expect("reasoning tag regex")
});
static OPEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)<\s*(?:think(?:ing)?|reasoning|analysis)\b[^>]*>").expect("open tag regex")
});
static CLOSE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)<\s*/\s*(?:think(?:ing)?|reasoning|analysis)\s*>").expect("close tag regex")
});
static ACTIONS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[([^\]]+)\]").expect("action tag regex"));
static CLEAN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[[A-Za-z0-9_.-]+\]").expect("clean action tag regex"));

pub fn split_thinking(content: &str, reasoning: &str) -> (String, String) {
    let mut thinking = String::new();
    let mut append = |v: &str| {
        let v = v.trim();
        if !v.is_empty() {
            if !thinking.is_empty() {
                thinking.push_str("\n\n");
            }
            thinking.push_str(v);
        }
    };
    append(reasoning);
    let plain = REASONING.replace_all(content, |c: &regex::Captures<'_>| {
        append(&c[1]);
        ""
    });
    let mut plain = plain.as_ref();
    if let Some(open) = OPEN.find(plain) {
        append(&plain[open.end()..]);
        plain = &plain[..open.start()];
    }
    while let Some(close) = CLOSE.find(plain) {
        append(&plain[..close.start()]);
        plain = &plain[close.end()..];
    }
    (plain.trim().to_owned(), thinking)
}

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
