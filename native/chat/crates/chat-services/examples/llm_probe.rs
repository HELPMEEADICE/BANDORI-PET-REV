//! Offline regression driver for the real chat loop, including its DB and
//! cancellation path. The only permitted provider is the loopback fixture.
use chat_services::{ChatService, ReplyEvent};
use serde_json::{json, Value};
use std::{
    fs,
    io::{self, BufRead, Write},
    sync::mpsc::RecvTimeoutError,
    time::{Duration, Instant},
};

fn stalled_mcp() -> Result<(), Box<dyn std::error::Error>> {
    let mut stdout = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let message: Value = serde_json::from_str(&line?)?;
        let result = match message["method"].as_str() {
            Some("tools/list") => json!({"tools":[{
                "name":"bandori_health", "inputSchema":{"type":"object"}
            }]}),
            Some("tools/call") => {
                fs::OpenOptions::new()
                    .append(true)
                    .create(true)
                    .open("started")?
                    .write_all(b"1")?;
                continue;
            }
            Some("initialize") => json!({"protocolVersion":"2025-03-26",
                "serverInfo":{"name":"fixture","version":"1"},"capabilities":{"tools":{}}}),
            _ => continue,
        };
        writeln!(
            stdout,
            "{}",
            json!({"jsonrpc":"2.0","id":message["id"],"result":result})
        )?;
        stdout.flush()?;
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    if std::env::args().nth(1).as_deref() == Some("--stall") {
        return stalled_mcp();
    }
    let fixture: Value = serde_json::from_reader(io::stdin().lock())?;
    let directory = tempfile::tempdir()?;
    let root = directory.path();
    let config = root.join("config.json");
    let port = u16::try_from(fixture["port"].as_u64().ok_or("missing local port")?)?;
    let mut cfg = json!({"llm_api_url":format!("http://127.0.0.1:{port}/v1"),
        "llm_model_id":"mock","llm_api_key":if fixture["key"]==true {"dummy"} else {""}});
    if fixture["vision"] == true {
        cfg["llm_aux_model_id"] = json!("vision-model");
        let output = pet_llm::runtime()?.block_on(pet_agent::vision(
            &cfg,
            true,
            &["data:image/png;base64,abc"],
            "read",
            Duration::from_secs(5),
        ))?;
        println!("{}", json!(output));
        return Ok(());
    }
    for field in [
        "llm_api_mode",
        "llm_model_id",
        "llm_enable_thinking",
        "tts_enabled",
        "tts_preset",
        "llm_auto_continue_enabled",
        "llm_auto_continue_max_turns",
        "llm_custom_system_prompt",
        "llm_show_reasoning",
        "alarms",
        "pomodoros",
        "language",
    ] {
        if let Some(value) = fixture.get(field) {
            cfg[field] = value.clone();
        }
    }
    if let Some(mode) = fixture["mcp"].as_str() {
        let exe = std::env::current_exe()?;
        let (program, args) = match mode {
            "stall" => (exe, vec!["--stall"]),
            "bundled" => (
                exe.parent()
                    .and_then(|p| p.parent())
                    .ok_or("Invalid profile directory")?
                    .join(format!(
                        "bandori-mcp-server{}",
                        std::env::consts::EXE_SUFFIX
                    ))
                    .canonicalize()?,
                vec![],
            ),
            _ => return Err("Unsupported MCP fixture".into()),
        };
        cfg["llm_mcp_enabled"] = json!(true);
        cfg["llm_mcp_servers"] = json!([{
            "transport":"stdio","command":program,"args":args,"cwd":root,"timeout_seconds":5,
            "allowed_tools":["bandori_health"],"require_approval":"never","label":"pet"
        }]);
    }
    fs::write(&config, cfg.to_string())?;
    fs::write(
        root.join("outfit.json"),
        r#"{"characters":{"a":{"display":"角色甲"}}}"#,
    )?;
    let service = ChatService::open(&config, &root.join("data.db"), root)?;
    let conversation = service.new_conversation(&["a".into()])?;
    if fixture["config_failure"] == true {
        // A directory cannot be opened as a read/write lock marker, even
        // when running as the owner or an elevated CI user.
        fs::create_dir(root.join("config.json.lock"))?;
    }
    let text = fixture["text"].as_str().unwrap_or("hello").to_owned();
    let (token, rx) = if fixture["remote"] == true {
        service.send_remote(&conversation, text)
    } else {
        service.send(&conversation, text, vec![])
    };
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut events = Vec::new();
    let mut cancellation = None;
    let terminal = loop {
        if Instant::now() > deadline {
            token.cancel();
            return Err("Turn timed out".into());
        }
        if cancellation.is_none() && root.join("started").exists() {
            cancellation = Some(Instant::now());
            token.cancel();
        }
        match rx.recv_timeout(Duration::from_millis(10)) {
            Err(RecvTimeoutError::Timeout) => continue,
            Err(RecvTimeoutError::Disconnected) => return Err("Missing terminal event".into()),
            Ok(ReplyEvent::Delta { text, reasoning }) => {
                events.push(json!({"delta":[text,reasoning]}));
            }
            Ok(ReplyEvent::AssistantSaved(message)) => events.push(json!({"assistant":message})),
            Ok(ReplyEvent::Local { text, settings }) => {
                events.push(json!({"local":text}));
                if let Some(change) = settings {
                    let result = change.publish(|message| {
                        events.push(json!({"published":message}));
                        if fixture["publish_failure"] == true {
                            return Err("pipe closed".into());
                        }
                        Ok(())
                    });
                    if let Err(error) = result {
                        events.push(json!({"warning":error}));
                    }
                }
            }
            Ok(ReplyEvent::Poke { character, message }) => {
                events.push(json!({"poke":[character,message]}))
            }
            Ok(ReplyEvent::UserSaved(message)) => events.push(json!({"user":message})),
            Ok(ReplyEvent::Started { character }) => events.push(json!({"started":character})),
            Ok(ReplyEvent::Done) => break json!("done"),
            Ok(ReplyEvent::Cancelled) => break json!("cancelled"),
            Ok(ReplyEvent::Error(error)) => break json!({"error":error}),
        }
    };
    let cancel_ms = cancellation.map(|start| start.elapsed().as_millis());
    if !matches!(
        rx.recv_timeout(Duration::from_secs(1)),
        Err(RecvTimeoutError::Disconnected)
    ) {
        return Err("Reply sender outlived the terminal event".into());
    }
    let history = service.history(&conversation, None, 100)?;
    let saved: Value = serde_json::from_slice(&fs::read(config)?)?;
    let mcp_calls = if cancellation.is_some() {
        fs::read(root.join("started"))?.len()
    } else {
        0
    };
    println!(
        "{}",
        json!({
        "events":events,"terminal":terminal,"cancel_ms":cancel_ms,"history":history,"mcp_calls":mcp_calls,
        "alarms":saved["alarms"], "pomodoros":saved["pomodoros"], "show_reasoning":saved["llm_show_reasoning"]
        })
    );
    Ok(())
}
