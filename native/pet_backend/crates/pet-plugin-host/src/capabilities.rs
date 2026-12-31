use crate::{
    error::{denied, failed_job, method_unknown, required},
    network,
    supervisor::Supervisor,
    transport::Peer,
    Error, Result,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use encoding_rs::{Encoding, UTF_8};
use pet_plugin_core::{
    can_enable, load_state, native_enabled, require_event, resolve_path, storage_call,
    valid_plugin_id,
};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs, io::Read, path::Path, rc::Rc};
use tokio::task::spawn_blocking;

const TEXT_LIMIT: usize = 2 << 20;

fn filesystem(root: &Path, id: &str, method: &str, data: &Value, grants: &Value) -> Result<Value> {
    let mode = if method == "filesystem.write_text" {
        "write"
    } else {
        "read"
    };
    let path = resolve_path(
        root,
        id,
        grants,
        mode,
        Path::new(data["path"].as_str().unwrap_or(".")),
    )?;
    let encoding = data["encoding"].as_str().unwrap_or("utf-8");
    let bom = encoding.eq_ignore_ascii_case("utf-8-sig");
    let codec = if bom {
        UTF_8
    } else {
        Encoding::for_label(encoding.as_bytes())
            .ok_or_else(|| Error::invalid("Unsupported text encoding"))?
    };
    let too_big = || Error::remote("file_limit", "Text file exceeds 2 MiB");
    match method {
        "filesystem.read_text" => {
            let meta = path.metadata()?;
            if !meta.is_file() {
                return Err(Error::invalid("Expected a regular file"));
            }
            if meta.len() > TEXT_LIMIT as u64 {
                return Err(too_big());
            }
            let mut bytes = Vec::new();
            fs::File::open(path)?
                .take(TEXT_LIMIT as u64 + 1)
                .read_to_end(&mut bytes)?;
            if bytes.len() > TEXT_LIMIT {
                return Err(too_big());
            }
            let raw = if bom {
                bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes)
            } else {
                &bytes
            };
            let text = codec
                .decode_without_bom_handling_and_without_replacement(raw)
                .ok_or_else(|| Error::invalid("Invalid text encoding"))?;
            Ok(Value::String(text.into_owned()))
        }
        "filesystem.write_text" => {
            let text = data["text"].as_str().unwrap_or_default();
            let (bytes, _, invalid) = codec.encode(text);
            if invalid {
                return Err(Error::invalid("Unsupported text in the requested encoding"));
            }
            let mut result = Vec::with_capacity(bytes.len() + 3);
            if bom {
                result.extend_from_slice(b"\xef\xbb\xbf");
            }
            result.extend_from_slice(&bytes);
            if result.len() > TEXT_LIMIT {
                return Err(too_big());
            }
            if path.try_exists()? && !path.is_file() {
                return Err(Error::invalid("Expected a regular file"));
            }
            if let Some(parent) = path.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(path, result)?;
            Ok(json!({"ok":true}))
        }
        "filesystem.list" => {
            let mut found = BTreeMap::new();
            for entry in fs::read_dir(path)? {
                let entry = entry?;
                let name = entry.file_name().to_string_lossy().into_owned();
                let key = (name.to_lowercase(), name.clone());
                if found.len() == 500 && found.last_key_value().is_some_and(|(k, _)| k <= &key) {
                    continue;
                }
                let meta = entry.path().symlink_metadata()?;
                found.insert(
                    key,
                    json!({"name":name,"path":entry.path(),"is_dir":meta.is_dir(),
                    "size":if meta.is_file(){meta.len()}else{0}}),
                );
                if found.len() > 500 {
                    found.pop_last();
                }
            }
            Ok(Value::Array(found.into_values().collect()))
        }
        _ => Err(method_unknown()),
    }
}

impl Supervisor {
    pub async fn plugin(
        self: &Rc<Self>,
        peer: &Peer,
        id: &str,
        method: &str,
        data: Value,
        native: bool,
    ) -> Result<Value> {
        if !valid_plugin_id(id) || !data.is_object() || self.options.safe_mode {
            return Err(denied());
        }
        let grants = if native {
            let path = self.options.home.join("plugins.json");
            let owner = id.to_owned();
            let component = peer
                .identity
                .strip_prefix("native:")
                .unwrap_or(&peer.identity)
                .to_owned();
            let grants = spawn_blocking(move || -> Result<Value> {
                let state = load_state(&path)?;
                let item = &state["plugins"][&owner];
                let active = item["active_version"].as_str().unwrap_or_default();
                let manifest = &item["versions"][active]["manifest"];
                if state["native_safe_mode"] == true
                    || !native_enabled(item)
                    || !can_enable(item)
                    || !manifest["entrypoints"][&component].is_string()
                {
                    return Err(denied());
                }
                Ok(item["granted_permissions"].clone())
            })
            .await
            .map_err(failed_job)??;
            self.sessions
                .borrow()
                .authorize(peer.key, "component", method)?;
            grants
        } else {
            self.workers.borrow().grants(id, peer.key)?
        };
        let root = self.options.home.join("data");
        match method {
            "events.emit" => {
                let event = required(&data, "event")?;
                require_event(id, native, &grants, "emit", event)?;
                self.dispatch(event, data["payload"].clone()).await
            }
            "services.call" | "services.call_next" => {
                self.service(id, &data, method == "services.call_next", native, &grants)
                    .await
            }
            "storage.get" | "storage.set" | "storage.keys" | "storage.delete" => {
                let id = id.to_owned();
                let method = method.to_owned();
                spawn_blocking(move || {
                    storage_call(
                        &root,
                        &id,
                        &method,
                        data["key"].as_str().unwrap_or_default(),
                        data["value"].clone(),
                    )
                })
                .await
                .map_err(failed_job)?
                .map_err(Error::from)
            }
            "filesystem.list" | "filesystem.read_text" | "filesystem.write_text" => {
                let id = id.to_owned();
                let method = method.to_owned();
                spawn_blocking(move || filesystem(&root, &id, &method, &data, &grants))
                    .await
                    .map_err(failed_job)?
            }
            "temporary.release" => {
                self.temporary
                    .borrow_mut()
                    .release(id, required(&data, "reference")?)?;
                Ok(json!({"ok":true}))
            }
            "temporary.read" => {
                let offset = data["offset"].as_u64().unwrap_or_default();
                let size = data["size"]
                    .as_u64()
                    .unwrap_or(512 << 10)
                    .clamp(1, 512 << 10) as usize;
                let (bytes, eof) = self.temporary.borrow_mut().read(
                    id,
                    required(&data, "reference")?,
                    offset,
                    size,
                )?;
                Ok(
                    json!({"offset":offset,"next_offset":offset+bytes.len() as u64,"eof":eof,
                    "body_base64":STANDARD.encode(bytes)}),
                )
            }
            "network.request" => {
                let _permit = self.network.try_acquire().map_err(|_| Error::Busy)?;
                let (mut result, body) = network::plugin_request(&data, &grants).await?;
                self.sessions.borrow().authorize(
                    peer.key,
                    if native { "component" } else { "plugin" },
                    method,
                )?;
                if body.len() <= 1 << 20 {
                    result["body_base64"] = json!(STANDARD.encode(body));
                } else {
                    let reference = crate::credential()?;
                    self.temporary
                        .borrow_mut()
                        .store(&root, id, &reference, &body)?;
                    result["body_ref"] = json!({"reference":reference,"size":body.len()});
                }
                Ok(result)
            }
            "log.write" => {
                self.log(id, &data).await?;
                Ok(json!({"ok":true}))
            }
            _ => {
                let changed = self
                    .routes
                    .borrow_mut()
                    .registration(peer, id, method, &data, native, &grants)?;
                if changed {
                    self.contributions_changed();
                }
                Ok(json!({"ok":true}))
            }
        }
    }
}
