//! Only an explicit preview can open an output device. The offline command
//! accepts the same single request without starting or loading the application.
use super::{now_ms, Method, Request, MAX_FRAME};
use anyhow::{ensure, Context};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    future::Future,
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    time::Duration,
};
use tokio::sync::oneshot;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Preview {
    text: String,
    character: String,
    config: Value,
}

fn valid_character(name: &str) -> bool {
    !name.trim().is_empty()
        && !matches!(name, "." | "..")
        && !name.contains(['/', '\\', ':'])
        && !name.chars().any(char::is_control)
}

fn valid_config(cfg: &Value) -> bool {
    let Some(fields) = cfg.as_object() else {
        return false;
    };
    fields.iter().all(|(key, value)| match key.as_str() {
        "tts_preset" => matches!(value.as_str(), Some("irodori" | "qwen3")),
        "tts_reference_character" => value
            .as_str()
            .is_some_and(|v| v.is_empty() || valid_character(v)),
        "tts_language" => value.is_string(),
        "tts_api_url" => value.as_str().is_some_and(|url| !url.is_empty()),
        "tts_translate_to_selected_language" | "tts_use_reference_text" | "tts_streaming" => {
            value.is_boolean()
        }
        "tts_speed_rate" | "tts_temperature" => value.is_number(),
        "llm_api_url" | "llm_api_key" | "llm_model_id" | "llm_aux_api_url" | "llm_aux_api_key"
        | "llm_aux_model_id" => value.is_null() || value.is_string(),
        "llm_aux_enable_thinking" => value.is_null() || value.is_boolean(),
        _ => false,
    }) && fields.contains_key("tts_api_url")
}

pub(super) fn started(id: u64) -> Value {
    json!({"version":1, "id":id, "event":"audio.started","data":{}})
}

pub(super) async fn preview<F>(
    root: PathBuf,
    params: Value,
    notify: impl FnOnce() -> F,
) -> Result<Value, &'static str>
where
    F: Future<Output = Result<(), &'static str>>,
{
    let p: Preview = serde_json::from_value(params).map_err(|_| "invalid_request")?;
    if p.text.trim().is_empty() || !valid_character(&p.character) || !valid_config(&p.config) {
        return Err("invalid_request");
    }
    let (start, rx) = oneshot::channel();
    let mut job = pet_speech::speak_with_start(
        root,
        p.config,
        p.character,
        p.text,
        |_, _| {},
        move || {
            let _ = start.send(());
        },
    )
    .map_err(|_| "audio_unavailable")?;
    if rx.await.is_ok() {
        notify().await?;
    } else {
        return match job.wait().await {
            Ok(()) => Err("audio_empty"),
            Err(_) => Err("speech_failed"),
        };
    }
    job.wait().await.map_err(|_| "speech_failed")?;
    Ok(json!(true))
}

fn send(frame: Value) -> io::Result<()> {
    let mut out = io::stdout().lock();
    writeln!(out, "RUNTIME\t{frame}")?;
    out.flush()
}

fn request(line: &str) -> anyhow::Result<Request> {
    let raw = line.strip_prefix("RUNTIME\t").context("invalid frame")?;
    ensure!(
        crate::config::exact_integers(raw.as_bytes()),
        "invalid frame"
    );
    let req: Request = serde_json::from_str(raw).map_err(|_| anyhow::anyhow!("invalid request"))?;
    ensure!(
        req.version == 1 && matches!(req.method, Method::Speech),
        "invalid request"
    );
    Ok(req)
}

pub(crate) fn offline() -> anyhow::Result<()> {
    let mut args = std::env::args_os().skip(2);
    let root = PathBuf::from(args.next().context("missing application directory")?);
    ensure!(
        root.is_absolute() && root.is_dir() && args.next().is_none(),
        "invalid application directory"
    );
    let mut line = String::new();
    let n = io::stdin()
        .lock()
        .take(MAX_FRAME as u64 + 1)
        .read_line(&mut line)?;
    ensure!(n <= MAX_FRAME && line.ends_with('\n'), "invalid frame");
    let req = request(&line)?;
    let deadline = req.expires_ms.unwrap_or_else(|| now_ms() + 30_000);
    let remaining = deadline.saturating_sub(now_ms()).min(120_000);
    let id = req.id;
    let (stopped, cancel) = oneshot::channel();
    // Only one request per child. Any further input (including runtime.cancel)
    // or EOF revokes the request, even if the UI was killed unexpectedly.
    std::thread::Builder::new()
        .name("preview owner".into())
        .spawn(move || {
            let _ = io::stdin().read(&mut [0]);
            let _ = stopped.send(());
        })?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()?;
    let result = runtime.block_on(async {
        tokio::select! {
            biased;
            _ = cancel => Err("cancelled"),
            _ = tokio::time::sleep(Duration::from_millis(remaining)) => Err("timeout"),
            res = preview(root, req.params, || async {
                send(started(id)).map_err(|_| "unavailable")
            }), if remaining != 0 => res,
        }
    });
    send(match result {
        Ok(value) => json!({"version":1,"id":id,"result":value}),
        Err(code) => json!({"version":1,"id":id,"error":{"code":code}}),
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preview_accepts_only_the_current_settings_fields() {
        let mut cfg = json!({"tts_api_url":"http://127.0.0.1:9880", "tts_reference_character":"rs_akira",
            "tts_translate_to_selected_language":false, "llm_aux_api_key": null, "tts_preset":"irodori"});
        assert!(valid_config(&cfg));
        for invalid in ["", ".", "..", "a/b", "c:\\private", "a\nb"] {
            assert!(!valid_character(invalid));
        }
        cfg["tts_reference_character"] = json!("../secret");
        assert!(!valid_config(&cfg));
        cfg["tts_reference_character"] = json!("");
        assert!(valid_config(&cfg));
        cfg["companion_enabled"] = json!(true);
        assert!(!valid_config(&cfg));
        assert!(!valid_config(&json!({})));
    }

    #[test]
    fn offline_accepts_one_private_preview_only() {
        let line = |method: &str| {
            format!(
                "RUNTIME\t{}",
                json!({"version":1,"id":1,"method":method,"params":{}})
            )
        };
        assert!(request(&line("audio.test_speech")).is_ok());
        assert!(request(&line("runtime.shutdown")).is_err());
        assert!(request(&line("config.patch")).is_err());
        assert!(request("not a request").is_err());
    }
}
