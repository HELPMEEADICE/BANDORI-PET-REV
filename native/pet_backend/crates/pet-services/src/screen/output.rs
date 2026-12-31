use super::Result;
use caseless::Caseless;
use regex::Regex;
use std::{collections::VecDeque, sync::LazyLock};

/// The agent has already removed reasoning and action tags. Do not forward
/// a control token, an unexpectedly large response, or a fenced wrapper.
pub(super) fn clean(raw: &str) -> Result<String> {
    let input = raw.trim();
    let inner = input
        .strip_prefix("```")
        .and_then(|s| s.strip_suffix("```"))
        .and_then(|s| s.split_once('\n'))
        .filter(|(name, _)| !name.contains('`'))
        .map_or(input, |(_, body)| body);
    let mut rows = inner.lines().map(str::trim).filter(|s| !s.is_empty());
    let output = rows.by_ref().take(7).collect::<Vec<_>>();
    if output.len() > 6 {
        return Err("invalid_format");
    }
    let text = output.join("\n");
    if text.eq_ignore_ascii_case("NO_SPEAK") {
        return Err("no_speak");
    }
    if text.eq_ignore_ascii_case("NO_VISION") {
        return Err("vision_unavailable");
    }
    if text.is_empty() {
        return Err("empty_output");
    }
    if text.chars().take(401).count() > 400 {
        return Err("invalid_format");
    }
    Ok(text)
}

fn key(text: &str) -> Vec<char> {
    static PUNCT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[\p{P}\s]").expect("Unicode punctuation"));
    let folded: String = text.chars().default_case_fold().collect();
    PUNCT.replace_all(&folded, "").chars().collect()
}

/// SequenceMatcher(..., autojunk=False) chooses the longest contiguous match,
/// breaking ties by earliest input and then earliest reference position. The
/// remaining left/right ranges are independent. Both inputs are at most 400
/// original characters and at most three references are compared per round.
fn similar(a: &[char], b: &[char]) -> bool {
    let length = a.len() + b.len();
    let enough = |matched: usize| matched * 200 >= length * 93;
    if !enough(a.len().min(b.len())) {
        return false;
    }
    if a == b {
        return true;
    }
    let mut todo = vec![(a, b)];
    let mut total = 0;
    let mut widths = vec![0; b.len() + 1];
    while let Some((a, b)) = todo.pop() {
        let mut best = (0, 0, 0);
        widths[..=b.len()].fill(0);
        for (i, &ch) in a.iter().enumerate() {
            let mut previous = 0;
            for (j, &reference) in b.iter().enumerate() {
                let width = if ch == reference { previous + 1 } else { 0 };
                previous = std::mem::replace(&mut widths[j + 1], width);
                if width > best.2 {
                    best = (i + 1 - width, j + 1 - width, width);
                }
            }
        }
        let (i, j, n) = best;
        if n == 0 {
            continue;
        }
        total += n;
        if enough(total) {
            return true;
        }
        if i > 0 && j > 0 {
            todo.push((&a[..i], &b[..j]));
        }
        if i + n < a.len() && j + n < b.len() {
            todo.push((&a[i + n..], &b[j + n..]));
        }
    }
    false
}

#[derive(Default)]
pub(super) struct Recent(VecDeque<((String, String), VecDeque<String>)>);
impl Recent {
    pub fn list(&self, user: &str, character: &str) -> Vec<String> {
        self.0
            .iter()
            .find(|((u, c), _)| u == user && c == character)
            .map(|(_, v)| v.iter().cloned().collect())
            .unwrap_or_default()
    }
    pub fn accept(&mut self, user: &str, character: &str, text: String) {
        let index = self
            .0
            .iter()
            .position(|((u, c), _)| u == user && c == character);
        let mut entry = index
            .and_then(|i| self.0.remove(i))
            .unwrap_or_else(|| ((user.to_owned(), character.to_owned()), VecDeque::new()));
        entry.1.push_back(text);
        if entry.1.len() > 3 {
            entry.1.pop_front();
        }
        self.0.push_front(entry);
        self.0.truncate(32);
    }
}

pub(super) fn duplicate(text: &str, recent: &[String]) -> bool {
    let candidate = key(text);
    recent.iter().any(|old| similar(&candidate, &key(old)))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn unicode_fences_and_limits() {
        let (content, _) = pet_agent::text::split_thinking(
            "<thinking>hidden</thinking>```text\n[smile]也可以。可是……不必\n```",
            "",
        );
        assert_eq!(
            clean(&pet_agent::text::strip_actions(&content)),
            Ok("也可以。可是……不必".into())
        );
        for phrase in [
            "a".repeat(94) + "。",
            "中".repeat(180),
            "Dr. A saw 3.14... no rush".into(),
            "a".repeat(400),
        ] {
            assert_eq!(clean(&phrase), Ok(phrase));
        }
        assert_eq!(clean(&("a\n\n".repeat(5) + "b")), Ok("a\n".repeat(5) + "b"));
        assert_eq!(
            clean("```text\n  NO_VISION \n```"),
            Err("vision_unavailable")
        );
        assert_eq!(clean("\nno_speak\n"), Err("no_speak"));
        assert_eq!(clean(" 甲 \n \n 乙 "), Ok("甲\n乙".into()));
        assert_eq!(clean(&"文".repeat(401)), Err("invalid_format"));
        assert_eq!(clean(&"文\n".repeat(7)), Err("invalid_format"));
        assert_eq!(clean("    "), Err("empty_output"));
    }
    #[test]
    fn repeat_is_punctuation_insensitive_and_profile_scoped() {
        let mut recent = Recent::default();
        recent.accept("a", "c", "Straße，好！".into());
        assert!(duplicate("STRASSE 好.", &recent.list("a", "c")));
        assert!(!duplicate("STRASSE 好.", &recent.list("b", "c")));
        assert!(duplicate("abcdefghijklmnop", &["abcDefghijXlmnop".into()]));
        assert!(!duplicate("abcdefghijk", &["abcdefghijX".into()]));
        for s in ["1", "2", "3"] {
            recent.accept("a", "c", s.into());
        }
        assert_eq!(recent.list("a", "c"), ["1", "2", "3"]);
    }
}
