//! Hide gestures and private source metadata even when their delimiters are
//! fragmented across model deltas. Each byte is inspected once. Only an
//! ambiguous prefix is buffered, never a complete JSON reference list.

const KEYS: [&str; 3] = ["web_search_sources", "search_sources", "sources"];

#[derive(Default)]
enum State {
    #[default]
    Text,
    Tag,
    Open,
    Key(usize),
    Colon,
    List,
    Sources {
        objects: usize,
        quoted: bool,
        escape: bool,
    },
}

#[derive(Default)]
pub(super) struct Markup {
    state: State,
    pending: String,
}

impl Markup {
    pub(super) fn push(&mut self, input: String) -> String {
        if matches!(self.state, State::Text) && !input.contains(['[', '{']) {
            return input;
        }
        let mut output = String::with_capacity(input.len());
        for ch in input.chars() {
            match &mut self.state {
                State::Sources {
                    objects,
                    quoted,
                    escape,
                } => {
                    if *escape {
                        *escape = false;
                    } else if *quoted && ch == '\\' {
                        *escape = true;
                    } else if ch == '"' {
                        *quoted = !*quoted;
                    } else if !*quoted && ch == '{' {
                        *objects += 1;
                    } else if !*quoted && ch == '}' {
                        *objects -= 1;
                        if *objects == 0 {
                            self.state = State::Text;
                        }
                    }
                    continue;
                }
                State::Tag if ch == ']' && self.pending.len() > 1 => {
                    self.pending.clear();
                    self.state = State::Text;
                    continue;
                }
                State::Tag if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') => {
                    self.pending.push(ch);
                    continue;
                }
                State::Open | State::Colon | State::List if ch.is_whitespace() => {
                    self.pending.push(ch);
                    continue;
                }
                State::Open if ch == '"' => {
                    self.pending.push(ch);
                    self.state = State::Key(self.pending.len());
                    continue;
                }
                State::Key(start) if ch == '"' && KEYS.contains(&&self.pending[*start..]) => {
                    self.pending.push(ch);
                    self.state = State::Colon;
                    continue;
                }
                State::Key(start)
                    if KEYS.iter().any(|key| {
                        key.strip_prefix(&self.pending[*start..])
                            .is_some_and(|tail| tail.starts_with(ch))
                    }) =>
                {
                    self.pending.push(ch);
                    continue;
                }
                State::Colon if ch == ':' => {
                    self.pending.push(ch);
                    self.state = State::List;
                    continue;
                }
                State::List if ch == '[' => {
                    self.pending.clear();
                    self.state = State::Sources {
                        objects: 1,
                        quoted: false,
                        escape: false,
                    };
                    continue;
                }
                State::Text => {}
                _ => {
                    output.push_str(&self.pending);
                    self.pending.clear();
                    self.state = State::Text;
                }
            }
            match ch {
                '[' | '{' => {
                    self.pending.push(ch);
                    self.state = if ch == '[' { State::Tag } else { State::Open };
                }
                _ => output.push(ch),
            }
        }
        output
    }

    pub(super) fn complete(input: String) -> String {
        let mut filter = Self::default();
        let mut text = filter.push(input);
        // A partial, ordinary bracket or JSON fragment is literal at EOF.
        // Confirmed citations have already been discarded.
        text.push_str(&filter.pending);
        text
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_spaces_and_drops_split_actions_and_reference_objects() {
        let input = concat!(
            "Hello [smile]world ",
            r#"{ "web_search_sources" : [{"title":"ref"}]}"#,
            " again!"
        );
        let mut filter = Markup::default();
        let mut result = String::new();
        for ch in input.chars() {
            result.push_str(&filter.push(ch.into()));
        }
        assert_eq!(result, "Hello world  again!");
        assert_eq!(Markup::complete(input.to_owned()), result);
        for key in KEYS {
            let payload = serde_json::json!({key:[{"title":"} \" source [{", "data":{"a":1}}]});
            assert_eq!(Markup::complete(format!("前{payload}后[DONE]")), "前后");
        }
    }

    #[test]
    fn preserves_ordinary_text_and_discards_truncated_confirmed_sources() {
        for text in [
            "[你好]",
            "a [test",
            "[]",
            "{\"source\":[]}",
            "{x} {",
            "a {\"sources\":false}",
        ] {
            assert_eq!(Markup::complete(text.into()), text);
        }
        assert_eq!(
            Markup::complete("hi {\"sources\":[{\"hidden\":".into()),
            "hi "
        );
    }
}
