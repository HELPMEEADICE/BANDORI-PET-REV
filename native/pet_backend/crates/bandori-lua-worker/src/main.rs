//! One LuaJIT guest per process. Only the host can grant application services.
mod guest;

use anyhow::{bail, Context, Result};
use guest::Guest;
use pet_plugin_rpc::worker::Peer;
use serde_json::json;
use std::{cell::RefCell, env, path::Path, rc::Rc};

fn main() -> Result<()> {
    let args = env::args_os().skip(1).collect::<Vec<_>>();
    match args.as_slice() {
        [mode, root, entry] if mode == "--validate" => {
            Guest::validate(Path::new(root), Path::new(entry))
        }
        [mode, root, entry, id] if mode == "--run" => {
            let id = id.to_str().context("Invalid plugin id")?;
            let peer = Rc::new(RefCell::new(Peer::connect(id, "lua")?));
            let result = run(Path::new(root), Path::new(entry), id, peer.clone());
            if result.is_err() {
                let _ = peer.borrow_mut().notify(
                    "plugin.fault",
                    &json!({"kind":"lua", "message":"Lua worker execution failed"}),
                );
            }
            result
        }
        _ => bail!("expected --validate ROOT ENTRY or --run ROOT ENTRY PLUGIN_ID"),
    }
}

fn run(root: &Path, entry: &Path, id: &str, peer: Rc<RefCell<Peer>>) -> Result<()> {
    let transport = peer.clone();
    let guest = Guest::activate(root, entry, id, move |method, params| {
        let mut response = transport.try_borrow_mut()?.capability(method, params)?;
        if response["error"].is_object() {
            bail!(
                "{}",
                response["error"]["message"]
                    .as_str()
                    .unwrap_or("Plugin RPC failed")
            );
        }
        Ok(response["result"].take())
    })?;
    peer.borrow_mut()
        .notify("plugin.ready", &json!({"plugin_id":id, "language":"lua"}))?;
    loop {
        let msg = peer.borrow_mut().receive()?;
        let params = &msg["params"];
        let request = msg["kind"] == "request";
        let key = &msg["id"];
        match msg["method"].as_str() {
            Some("callback.invoke" | "callback.notify") => {
                let callback = params["callback_id"]
                    .as_str()
                    .context("Missing callback id")?;
                let callback = peer.borrow().callback_id(callback)?;
                match guest.invoke(callback, &params["payload"]) {
                    Ok(value) if request => peer.borrow_mut().reply(key, value)?,
                    Ok(_) => (),
                    Err(e) => {
                        if request {
                            peer.borrow_mut()
                                .reject(key, "lua_error", "Lua callback failed")?;
                        }
                        return Err(e);
                    }
                }
            }
            Some("plugin.shutdown") => {
                guest.deactivate(params["reason"].as_str().unwrap_or("shutdown"))?;
                if request {
                    peer.borrow_mut().reply(key, json!({"ok":true}))?;
                }
                return Ok(());
            }
            Some("plugin.ping") if request => peer.borrow_mut().reply(key, json!({"ok":true}))?,
            _ if request => {
                peer.borrow_mut()
                    .reject(key, "method_not_found", "Unknown worker method")?
            }
            _ => (),
        }
    }
}
