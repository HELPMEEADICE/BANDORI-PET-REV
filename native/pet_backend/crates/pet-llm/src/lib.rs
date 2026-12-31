//! OpenAI-compatible protocol shared by Qt and native Chat.
mod thinking;
pub use thinking::split_thinking;

pub const OPENAI_COMPAT_USER_AGENT:&str="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

mod output;
pub use output::{Call, Delta, Output};
use serde_json::Value;
pub type Result<T> = std::result::Result<T, String>;
const EVENT: usize = 4 * 1024 * 1024;
pub const LIMIT: usize = 64 * 1024 * 1024;

#[derive(Default)]
pub struct Decoder {
    line: Vec<u8>,
    data: Vec<u8>,
    bytes: usize,
    pub frames: usize,
    pub output: Output,
    error_event: bool,
    responses: bool,
}
impl Decoder {
    pub fn new(tags: bool) -> Self {
        let mut d = Self::default();
        d.output.tags = tags;
        d
    }
    pub fn done(&self) -> bool {
        self.output.terminal
    }
    pub fn feed(&mut self, chunk: &[u8]) -> Result<Vec<Delta>> {
        self.bytes = self.bytes.saturating_add(chunk.len());
        if self.bytes > LIMIT {
            return Err("Response too large".into());
        }
        let mut events = vec![];
        for piece in chunk.split_inclusive(|b| *b == b'\n') {
            if self.done() {
                break;
            }
            if self.line.len() + piece.len() > EVENT {
                return Err("Line too large".into());
            }
            self.line.extend_from_slice(piece);
            if piece.ends_with(b"\n") {
                self.line(&mut events)?;
            }
        }
        Ok(events)
    }
    fn line(&mut self, out: &mut Vec<Delta>) -> Result<()> {
        let raw = std::str::from_utf8(&self.line)
            .map_err(|_| "Invalid UTF-8")?
            .trim_end_matches(['\r', '\n'])
            .trim_start_matches('\u{feff}');
        if raw.is_empty() {
            if self.error_event {
                return Err("Stream error".into());
            }
            self.dispatch(out)?;
        } else if let Some(value) = raw.strip_prefix("event:") {
            self.error_event = value.trim() == "error";
        } else if let Some(data) = raw.strip_prefix("data:") {
            let data = data.strip_prefix(' ').unwrap_or(data);
            if self.data.len() + data.len() + 1 > EVENT {
                return Err("Event too large".into());
            }
            self.data.extend_from_slice(data.as_bytes());
            self.data.push(b'\n');
        } else if raw.trim_start().starts_with(['{', '[']) {
            self.data.extend_from_slice(raw.as_bytes());
            self.dispatch(out)?;
        } else if !raw.starts_with([':', ' '])
            && !raw.starts_with("id:")
            && !raw.starts_with("retry:")
        {
            return Err("Invalid JSON stream".into());
        }
        self.line.clear();
        Ok(())
    }
    fn dispatch(&mut self, out: &mut Vec<Delta>) -> Result<()> {
        // Some compatible endpoints omit the blank separator between complete objects.
        let mut bytes = self.data.as_slice();
        while !bytes.is_empty() {
            if bytes[0].is_ascii_whitespace() {
                bytes = &bytes[1..];
                continue;
            }
            if bytes.starts_with(b"[DONE]") && bytes[6..].iter().all(u8::is_ascii_whitespace) {
                if self.responses && !self.output.complete {
                    return Err("Missing Responses completion event".into());
                }
                self.output.complete = true;
                self.output.terminal = true;
                break;
            }
            let mut stream = serde_json::Deserializer::from_slice(bytes).into_iter::<Value>();
            let item = stream
                .next()
                .ok_or("Empty JSON")?
                .map_err(|_| "Invalid JSON in stream")?;
            self.responses |= item["type"]
                .as_str()
                .is_some_and(|t| t.starts_with("response."));
            self.output.frame(&item, out)?;
            self.frames += 1;
            if self.done() {
                break;
            }
            bytes = &bytes[stream.byte_offset()..];
        }
        self.data.clear();
        Ok(())
    }
    pub fn finish(&mut self) -> Result<Vec<Delta>> {
        let mut events = vec![];
        if !self.done() && !self.line.is_empty() {
            self.line(&mut events)?;
        }
        if self.error_event {
            return Err("Stream error".into());
        }
        if !self.done() {
            self.dispatch(&mut events)?;
        }
        self.output.append("", "", &mut events, true)?;
        if !self.output.complete {
            return Err("模型回复不完整 (missing completion marker or completion event)".into());
        }
        if !self.output.calls.is_empty() {
            if matches!(
                self.output.finish_reason.as_str(),
                Some("length" | "content_filter")
            ) {
                return Err("Truncated tool call".into());
            }
            for call in self.output.calls.values() {
                if call.name.is_empty()
                    || (!call.arguments.trim().is_empty()
                        && !serde_json::from_str::<Value>(&call.arguments)
                            .is_ok_and(|v| v.is_object()))
                {
                    return Err("Invalid tool call arguments".into());
                }
            }
        }
        if (self.output.tags || self.frames == 0)
            && self.output.text.trim().is_empty()
            && self.output.calls.is_empty()
        {
            return Err("模型未返回可显示的内容".into());
        }
        self.output.terminal = true;
        Ok(events)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn boundaries() {
        let data=": hi\r\ndata: {\"choices\":\r\ndata: [{\"delta\":{\"content\":\"猫あ🙂\",\"thinking\":\"a\"}}]}\r\n\r\ndata: {\"choices\":[{\"finish_reason\":\"stop\"}],\"usage\":{\"total_tokens\":8}}\n\ndata: [DONE]\n\n";
        for i in 0..data.len() {
            let mut d = Decoder::default();
            let (a, b) = data.as_bytes().split_at(i);
            d.feed(a).unwrap();
            d.feed(b).unwrap();
            d.finish().unwrap();
            assert_eq!(d.output.text, "猫あ🙂");
            assert_eq!(d.output.reasoning, "a");
            assert_eq!(d.output.usage["total_tokens"], 8);
            assert_eq!(d.output.finish_reason, "stop");
        }
    }
    #[test]
    fn tools() {
        let mut d = Decoder::default();
        d.feed(br#"{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"a","function":{"name":"get","arguments":"{"}},{"index":1,"id":"b","function":{"name":"set","arguments":"{}"}}]}}]}
{"choices":[{"delta":{"tool_calls":[{"id":"a","function":{"name":"_it","arguments":"}"}}]},"finish_reason":"tool_calls"}]}
"#).unwrap();
        d.finish().unwrap();
        assert_eq!(d.output.calls[&0].name, "get_it");
        assert_eq!(d.output.calls[&0].arguments, "{}");
        assert_eq!(d.output.calls[&1].id, "b");
    }
    #[test]
    fn failures() {
        for case in [
            "",
            "data: {",
            "data: {\"choices\":[]}\n\n",
            "event: error\ndata: {}\n\n",
            "data: {\"type\":\"response.failed\"}\n\n",
        ] {
            let mut d = Decoder::default();
            assert!(d.feed(case.as_bytes()).and_then(|_| d.finish()).is_err());
        }
        assert!(Decoder::default().feed(&vec![0; EVENT + 1]).is_err());
    }
}
mod transport;
pub use transport::*;
mod endpoint;
pub use endpoint::{api_url, Endpoint};
mod history;
pub use history::responses_input;
