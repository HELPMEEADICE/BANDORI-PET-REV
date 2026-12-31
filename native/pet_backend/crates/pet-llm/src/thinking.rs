//! Non-stream reply normalization. Preserve explicitly supplied reasoning and
//! remove embedded reasoning even if the provider leaves the opening tag out.
use regex::Regex;
use std::sync::LazyLock;

static REASONING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?is)<\s*(?:think(?:ing)?|reasoning|analysis)\b[^>]*>(.*?)<\s*/\s*(?:think(?:ing)?|reasoning|analysis)\s*>").expect("reasoning tag regex")
});
static OPEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)<\s*(?:think(?:ing)?|reasoning|analysis)\b[^>]*>").expect("open tag regex")
});
static CLOSE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)<\s*/\s*(?:think(?:ing)?|reasoning|analysis)\s*>").expect("close tag regex")
});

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
