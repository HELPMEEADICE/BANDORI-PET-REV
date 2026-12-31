use pet_agent_cli::{ai_event, database_self_test, Result};
use serde_json::{json, Value};
use std::process::ExitCode;

fn parse(args: impl Iterator<Item = String>) -> Result<Value> {
    let mut event = json!({"source":"","state":"stream","title":"","text":""});
    let mut raw = None;
    let mut args = args.peekable();
    while let Some(arg) = args.next() {
        let (key, value) = if let Some((key, value)) = arg.split_once('=') {
            (key, value.to_owned())
        } else {
            (arg.as_str(), args.next().ok_or("Missing argument value")?)
        };
        match key {
            "--source" | "--state" | "--title" | "--text" => event[&key[2..]] = json!(value),
            "--character" | "--action" => {
                if !value.is_empty() {
                    event[&key[2..]] = json!(value);
                }
            }
            "--mode" if matches!(value.as_str(), "append" | "replace") => {
                event["mode"] = json!(value)
            }
            "--progress" => {
                event["progress"] = json!(value
                    .parse::<f64>()
                    .ok()
                    .filter(|n| n.is_finite())
                    .ok_or("Invalid progress")?)
            }
            "--ttl-ms" => {
                event["ttl_ms"] = json!(value.parse::<i64>().map_err(|_| "Invalid TTL")?)
            }
            "--raw-json" => {
                raw = Some(serde_json::from_str::<Value>(&value).map_err(|_| "Invalid --raw-json")?)
            }
            _ => return Err("Invalid event argument".into()),
        }
    }
    let event = raw.unwrap_or(event);
    if !event.is_object() {
        return Err("--raw-json must decode to an object".into());
    }
    Ok(event)
}

fn main() -> ExitCode {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    if args == ["-h"] || args == ["--help"] {
        println!("bandori-ai-event [--source NAME] [--state STATE] [--title TITLE] [--text TEXT] [--mode replace|append] [--progress NUMBER] [--action TAG] [--character ID] [--ttl-ms MS] [--raw-json JSON]");
        return ExitCode::SUCCESS;
    }
    let result = if args == ["--database-self-test"] {
        database_self_test()
    } else {
        match parse(args.into_iter()) {
            Ok(event) => ai_event(&event),
            Err(e) => {
                eprintln!("{e}");
                return ExitCode::from(2);
            }
        }
    };
    if let Err(e) = result {
        eprintln!("{e}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserves_arbitrary_event_fields_and_rejects_invalid_input() {
        let event = json!({"state":"thinking","text":"中文\n日本語🐈","extension":{"n":3}});
        assert_eq!(
            parse(["--raw-json".into(), event.to_string()].into_iter()).unwrap(),
            event
        );
        for pair in [
            ["--raw-json", "[]"],
            ["--mode", "unknown"],
            ["--progress", "NaN"],
            ["--ttl-ms", "one"],
        ] {
            assert!(parse(pair.into_iter().map(String::from)).is_err());
        }
    }
}
