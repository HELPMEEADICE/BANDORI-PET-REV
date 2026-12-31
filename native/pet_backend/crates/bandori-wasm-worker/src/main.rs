//! Dedicated worker for a single managed wasm32 plugin. No WASI, Python or Qt.
mod guest;

use anyhow::{bail, ensure, Context, Result};
use guest::Guest;
use pet_plugin_rpc::worker::Peer;
use serde_json::json;
use std::{env, path::Path};

fn main() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    match args.as_slice() {
        [mode, root, entry] if mode == "--validate" => {
            Guest::load(Path::new(root), Path::new(entry))?;
            Ok(())
        }
        [mode, root, entry, id] if mode == "--run" => {
            let id = id.to_str().context("invalid plugin id")?;
            let mut peer = Peer::connect(id, "wasm")?;
            let mut guest = match Guest::load(Path::new(root), Path::new(entry)) {
                Ok(guest) => guest,
                Err(error) => {
                    report_fault(&mut peer, &error);
                    return Err(error);
                }
            };
            guest.attach(peer);
            let result = run(&mut guest, id);
            if let Err(error) = &result {
                report_fault(guest.peer(), error);
            }
            result
        }
        _ => bail!("expected --validate ROOT ENTRY or --run ROOT ENTRY PLUGIN_ID"),
    }
}

fn report_fault(peer: &mut Peer, error: &anyhow::Error) {
    let _ = peer.notify(
        "plugin.fault",
        &json!({"kind":"wasm", "message":format!("{error:#}")}),
    );
}

fn run(guest: &mut Guest, plugin_id: &str) -> Result<()> {
    let result = guest
        .invoke(json!({"type":"activate", "plugin_id":plugin_id}))
        .context("WASM activation failed")?;
    ensure!(result.is_null(), "WASM activation must return null");
    guest.peer().notify(
        "plugin.ready",
        &json!({"plugin_id":plugin_id, "language":"wasm"}),
    )?;
    loop {
        let msg = guest.peer().receive()?;
        let params = &msg["params"];
        let id = &msg["id"];
        let request = msg["kind"] == "request";
        match msg["method"].as_str() {
            Some("callback.invoke" | "callback.notify") => {
                let callback = params["callback_id"]
                    .as_str()
                    .context("missing callback id")?;
                let callback = guest.peer().callback_id(callback)?;
                let result = guest.invoke(json!({
                    "type":"callback", "callback_id":callback, "payload":params["payload"]
                }));
                match result {
                    Ok(value) if request => guest.peer().reply(id, value)?,
                    Ok(_) => (),
                    Err(error) => {
                        if request {
                            guest
                                .peer()
                                .reject(id, "wasm_error", &format!("{error:#}"))?;
                        }
                        return Err(error);
                    }
                }
            }
            Some("plugin.shutdown") => {
                let reason = params["reason"].as_str().unwrap_or("shutdown");
                let result = guest.invoke(json!({"type":"deactivate", "reason":reason}))?;
                ensure!(result.is_null(), "WASM deactivation must return null");
                if request {
                    guest.peer().reply(id, json!({"ok":true}))?;
                }
                return Ok(());
            }
            Some("plugin.ping") if request => guest.peer().reply(id, json!({"ok":true}))?,
            _ if request => guest
                .peer()
                .reject(id, "method_not_found", "unknown worker method")?,
            _ => (),
        }
    }
}
