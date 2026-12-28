//! Convert a mixed Chat history to the structured Responses input used by Qt.
use serde_json::{json, Value};

pub fn responses_input(messages: Vec<Value>) -> (String, Vec<Value>) {
    let mut instructions = String::new();
    let mut input = Vec::with_capacity(messages.len());
    for mut msg in messages {
        if !msg.is_object() {
            continue;
        }
        let content = msg.get_mut("content").map(Value::take).unwrap_or_default();
        let role = msg["role"]
            .as_str()
            .filter(|r| matches!(*r, "assistant" | "system" | "tool" | "developer"))
            .unwrap_or("user");
        let text_type = if role == "assistant" {
            "output_text"
        } else {
            "input_text"
        };
        let mut parts = vec![];
        if let Value::Array(items) = content {
            for part in items {
                match part["type"].as_str() {
                    Some("text" | "input_text") => {
                        if let Some(text) = part["text"].as_str().filter(|v| !v.is_empty()) {
                            parts.push(json!({"type":text_type,"text":text}));
                        }
                    }
                    Some("image_url" | "input_image") => {
                        let url = &part["image_url"];
                        if let Some(url) = url
                            .as_str()
                            .or_else(|| url["url"].as_str())
                            .filter(|v| !v.is_empty())
                        {
                            parts.push(json!({"type":"input_image","image_url":url}));
                        }
                    }
                    _ => {}
                }
            }
        } else if let Value::String(text) = content {
            parts.push(json!({"type":text_type,"text":text}));
        }
        if parts.is_empty() {
            parts.push(json!({"type":text_type,"text":""}));
        }
        if role == "system" || role == "tool" {
            let text = parts
                .iter()
                .filter_map(|p| p["text"].as_str())
                .collect::<Vec<_>>()
                .join("\n");
            let text = text.trim();
            if role == "system" {
                if !instructions.is_empty() && !text.is_empty() {
                    instructions.push_str("\n\n")
                }
                instructions.push_str(text);
            } else if let Some(id) = ["tool_call_id", "call_id"]
                .iter()
                .find_map(|k| msg[*k].as_str().map(str::trim).filter(|s| !s.is_empty()))
            {
                input.push(json!({"type":"function_call_output","call_id":id,"output":text}));
            }
        } else {
            input.push(json!({"role":role,"content":parts}));
        }
    }
    (instructions, input)
}

#[test]
fn multimodal_history() {
    let (rules, items) = responses_input(vec![
        json!({"role":"system","content":"a"}),
        json!({"role":"system","content":[{"type":"text","text":"b"}]}),
        json!({"role":"assistant","content":"reply"}),
        json!({"role":"tool","tool_call_id":"t","content":"done"}),
        json!({"content":[{"type":"image_url","image_url":{"url":"data:x"}}]}),
    ]);
    assert_eq!(rules, "a\n\nb");
    assert_eq!(items[0]["content"][0]["type"], "output_text");
    assert_eq!(
        items[1],
        json!({"type":"function_call_output","call_id":"t","output":"done"})
    );
    assert_eq!(items[2]["content"][0]["image_url"], "data:x");
}
