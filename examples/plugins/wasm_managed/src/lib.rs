mod abi;

use abi::call;
use serde_json::{json, Value};

fn activate() -> Result<(), String> {
    call(
        "events.subscribe",
        json!({"subscription_id": "chat", "event": "chat.message.before", "priority": 10}),
    )?;
    call(
        "commands.register",
        json!({
            "registration_id": "hello",
            "spec": {
                "name": "wasmhello",
                "triggers": ["/wasmhello"],
                "description": "Count greetings from WASM"
            }
        }),
    )?;
    log("info", "WASM managed example activated");
    Ok(())
}

fn before_chat(payload: &Value) -> Value {
    const SUFFIX: &str = " [WASM plugin]";
    let text = payload["text"].as_str().unwrap_or_default();
    if text.is_empty() || text.ends_with(SUFFIX) {
        return Value::Null;
    }
    json!({"action": "continue", "patch": {"text": format!("{text}{SUFFIX}")}})
}

fn hello() -> Result<Value, String> {
    let stored = call("storage.get", json!({"key": "count"}))?;
    let count = match stored {
        Value::Null => 1,
        value => value
            .as_u64()
            .and_then(|n| n.checked_add(1))
            .ok_or("Invalid count")?,
    };
    call("storage.set", json!({"key": "count", "value": count}))?;
    Ok(json!({"text": format!("Hello from WASM #{count}")}))
}

fn log(level: &str, message: &str) {
    let _ = call("log.write", json!({"level": level, "message": message}));
}

fn handle(message: Value) -> Value {
    match message["type"].as_str() {
        Some("activate") => {
            if let Err(error) = activate() {
                log("error", &error);
                // Trap so that the worker cannot report a partial activation as ready.
                std::process::abort();
            }
        }
        Some("callback") => match message["callback_id"].as_str() {
            Some("chat") => return before_chat(&message["payload"]),
            Some("hello") => {
                return hello().unwrap_or_else(|error| {
                    log("error", &error);
                    json!({"text": "WASM counter unavailable"})
                })
            }
            _ => {}
        },
        Some("deactivate") => {
            let reason = message["reason"].as_str().unwrap_or_default();
            log("info", &format!("WASM managed example stopped: {reason}"));
        }
        _ => {}
    }
    Value::Null
}
