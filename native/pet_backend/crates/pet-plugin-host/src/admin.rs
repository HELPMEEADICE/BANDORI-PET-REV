//! Installation previews belong to the supervisor, never to the settings
//! client. A commit accepts only a random token and explicit policy choices.
use crate::{
    credential,
    error::{denied, failed_job, method_unknown, required},
    network,
    process::{command, validate},
    supervisor::Supervisor,
    Error, PluginOptions, Result,
};
use pet_plugin_core::{grant_subset, load_state, valid_plugin_id};
use pet_plugin_package as package;
use serde_json::{json, Value};
use std::{
    cell::{Cell, RefCell},
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
    rc::Rc,
    time::{Duration, Instant},
};
use tempfile::TempDir;
use tokio::{
    sync::Notify,
    task::{spawn_blocking, spawn_local},
    time::{sleep, timeout},
};

#[derive(Default)]
pub struct Administration {
    busy: Cell<bool>,
    previews: RefCell<HashMap<String, Preview>>,
    pub loaded: Cell<bool>,
    pub initialized: Notify,
}

struct Preview {
    owner: Option<u64>,
    dir: TempDir,
    response: Value,
    seal: String,
    created: Instant,
}
struct Inspection {
    dir: TempDir,
    staged: Value,
    findings: Vec<Value>,
    python: Vec<String>,
    lua: Vec<String>,
    wasm: Vec<String>,
    changes: Value,
}

fn ensure_home(home: &Path) -> Result<()> {
    for name in ["packages", "data", "staging", "logs"] {
        fs::create_dir_all(home.join(name))?;
    }
    Ok(())
}
fn prepare(options: &PluginOptions, source: &Path, hash: &str) -> Result<Inspection> {
    ensure_home(&options.home)?;
    let dir = tempfile::Builder::new()
        .prefix("install-")
        .tempdir_in(options.home.join("staging"))?;
    let payload = dir.path().join("payload");
    let state = load_state(&options.home.join("plugins.json"))?;
    let trusted = state["trusted_publishers"]
        .as_object()
        .into_iter()
        .flat_map(|p| p.keys().cloned())
        .collect::<Vec<_>>();
    let staged = package::stage(
        source,
        &payload,
        &trusted,
        &options.app_version,
        std::env::consts::OS,
        std::env::consts::ARCH,
    )?;
    if !hash.is_empty() && staged["package_sha256"] != hash.trim().to_ascii_lowercase() {
        return Err(Error::remote(
            "hash_mismatch",
            "Plugin package SHA-256 does not match the descriptor",
        ));
    }
    let manifest = &staged["manifest"];
    let id = required(manifest, "id")?;
    let changes = package::permission_changes(
        &state["plugins"][id]["permissions"],
        &manifest["permissions"],
    );
    let signed = matches!(
        staged["signature"]["status"].as_str(),
        Some("valid" | "valid_trusted" | "valid_untrusted")
    );
    let mut data = package::scan(&payload, manifest, signed)?;
    let list = |v: Value| -> Result<Vec<String>> {
        serde_json::from_value(v).map_err(|_| Error::Internal("Invalid package source list"))
    };
    let (python, lua) = list(data["sources"].take())?
        .into_iter()
        .partition(|s| s.to_ascii_lowercase().ends_with(".py"));
    let wasm = list(data["wasm"].take())?;
    let findings = serde_json::from_value(data["findings"].take())
        .map_err(|_| Error::Internal("Invalid package scan report"))?;
    Ok(Inspection {
        dir,
        staged,
        findings,
        python,
        lua,
        wasm,
        changes,
    })
}

async fn inspect(
    options: &PluginOptions,
    source: String,
    mut inspection: Inspection,
) -> Result<Preview> {
    let root = inspection.dir.path().join("payload");
    let manifest = &inspection.staged["manifest"];
    if !inspection.python.is_empty() {
        // CPython syntax compatibility is an on-demand property of Python
        // plugins. The worker only parses source, it never activates a package.
        let request = inspection.dir.path().join("python-sources.json");
        let reply = inspection.dir.path().join("python-findings.json");
        let bytes = serde_json::to_vec(
            &json!({"sources":inspection.python,"managed":manifest["execution"]=="managed"}),
        )
        .map_err(|_| Error::Internal("Could not encode the plugin source list"))?;
        fs::write(&request, bytes)?;
        let status = timeout(
            Duration::from_secs(30),
            validate(
                command(&options.python_worker)
                    .args(&options.python_args)
                    .arg("--inspect-python")
                    .arg(&root)
                    .arg(&request)
                    .arg(&reply),
            ),
        )
        .await
        .map_err(|_| Error::Timeout)??;
        if !status.success() || reply.metadata()?.len() > 16 << 20 {
            return Err(Error::Internal("Python plugin syntax inspection failed"));
        }
        let findings: Vec<Value> = serde_json::from_slice(&fs::read(&reply)?)
            .map_err(|_| Error::Internal("Invalid Python inspection report"))?;
        inspection.findings.extend(findings);
    }
    for (paths, worker, rule) in [
        (&inspection.lua, &options.lua_worker, "LUA_SYNTAX_ERROR"),
        (&inspection.wasm, &options.wasm_worker, "INVALID_WASM"),
    ] {
        for path in paths {
            let status = timeout(
                Duration::from_secs(10),
                validate(command(worker).arg("--validate").arg(&root).arg(path)),
            )
            .await;
            if !matches!(status,Ok(Ok(v)) if v.success()) {
                inspection.findings.push(json!({"path":path,"rule":rule,"severity":"critical","blocking":true,
                    "message":"Worker validation failed. Check the worker installation and the plugin source or ABI."}));
            }
        }
    }
    if inspection.findings.len() > 20_000 {
        return Err(Error::invalid("Too many plugin findings"));
    }
    let hash = required(&inspection.staged, "package_sha256")?;
    let report = package::report(
        manifest,
        inspection.findings,
        inspection.staged["signature"].clone(),
        hash,
    );
    let response = json!({"token":credential()?,"source":source,"manifest":manifest,"report":report,
        "requires_insecure_transport_confirmation":source.to_ascii_lowercase().starts_with("http://"),
        "permission_changes":inspection.changes});
    let seal = required(&inspection.staged, "payload_sha256")?.to_owned();
    Ok(Preview {
        owner: None,
        dir: inspection.dir,
        response,
        seal,
        created: Instant::now(),
    })
}

async fn preview(options: PluginOptions, remote: bool, data: &Value) -> Result<Preview> {
    let source = data[if remote { "url" } else { "path" }]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::invalid("Missing plugin package source"))?
        .to_owned();
    let path = PathBuf::from(&source);
    let hash = data["sha256"].as_str().unwrap_or_default().to_owned();
    let download = if remote {
        Some(network::download(&source, data["allow_insecure_http"] == true, false).await?)
    } else {
        None
    };
    let settings = options.clone();
    let inspection = spawn_blocking(move || -> Result<Inspection> {
        if let Some(bytes) = download {
            ensure_home(&settings.home)?;
            let stage = tempfile::tempdir_in(settings.home.join("staging"))?;
            let path = stage.path().join("download.bdplugin");
            fs::write(&path, bytes)?;
            prepare(&settings, &path, &hash)
        } else {
            prepare(&settings, &path, &hash)
        }
    })
    .await
    .map_err(failed_job)??;
    inspect(&options, source, inspection).await
}

fn commit(home: &Path, mut preview: Preview, data: &Value) -> Result<Value> {
    let store = package::Store {
        state: &home.join("plugins.json"),
        packages: &home.join("packages"),
    };
    preview.response["staging_path"] = json!(preview.dir.path());
    Ok(store.install(
        &home.join("staging"),
        preview.response,
        &preview.seal,
        Some(data["enable"] == true),
        data["trust_publisher"] == true,
        data["allow_downgrade"] == true,
    )?)
}
fn edit(
    home: &Path,
    id: &str,
    method: &str,
    data: &Value,
    staged: Option<Preview>,
) -> Result<Value> {
    let path = home.join("plugins.json");
    match method {
        "commit" => commit(home, staged.ok_or_else(denied)?, data),
        "set_enabled" => Ok(package::edit_record(
            &path,
            id,
            package::Action::Enable(data["enabled"] == true),
        )?),
        "set_permissions" => Ok(package::edit_record(
            &path,
            id,
            package::Action::Grant(data["permissions"].clone()),
        )?),
        "rollback" => Ok(package::edit_record(&path, id, package::Action::Rollback)?),
        "reload" => Ok(load_state(&path)?["plugins"][id].clone()),
        "uninstall" => {
            package::Store {
                state: &path,
                packages: &home.join("packages"),
            }
            .uninstall(&home.join("data"), id, data["delete_data"] == true)?;
            Ok(json!({"ok":true}))
        }
        _ => Err(method_unknown()),
    }
}

async fn check_update(id: &str, item: &Value) -> Result<Value> {
    let version = required(item, "active_version")?;
    let url = item["versions"][version]["manifest"]["update_url"]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::invalid("Plugin does not declare an update URL"))?;
    let payload = network::download(url, false, true).await?;
    Ok(package::update_descriptor(&payload, id, version)?)
}

async fn scan_updates(
    items: serde_json::Map<String, Value>,
    closing: impl Fn() -> bool,
    mut check: impl AsyncFnMut(&str, &Value) -> Result<Value>,
    mut publish: impl FnMut(&str, &Value),
) {
    for (id, item) in items {
        if closing() {
            break;
        }
        let result = check(&id, &item).await;
        if closing() {
            break;
        }
        if let Ok(update) = result {
            if update["update_available"] == true {
                publish(&id, &update["latest_version"]);
            }
        }
    }
}

impl Administration {
    pub fn discard_previews(&self, key: u64) {
        self.previews
            .borrow_mut()
            .retain(|_, p| p.owner != Some(key));
    }
    fn take_preview(&self, token: &str, owner: Option<u64>) -> Result<Option<Preview>> {
        let mut items = self.previews.borrow_mut();
        if items.get(token).is_some_and(|p| p.owner != owner) {
            return Err(denied());
        }
        Ok(items.remove(token))
    }
}

impl Supervisor {
    async fn installed(&self) -> Result<Value> {
        let path = self.options.home.join("plugins.json");
        Ok(spawn_blocking(move || load_state(&path))
            .await
            .map_err(failed_job)??["plugins"]
            .take())
    }
    pub fn schedule_updates(self: &Rc<Self>) {
        let host = self.clone();
        spawn_local(async move {
            sleep(Duration::from_secs(30)).await;
            while !host.closing.get() {
                if let Ok(Value::Object(items)) = host.installed().await {
                    scan_updates(
                        items,
                        || host.closing.get(),
                        check_update,
                        |id, version| {
                            host.inform(
                                "plugin.update_available",
                                json!({"plugin_id":id, "version":version}),
                            );
                        },
                    )
                    .await;
                }
                sleep(Duration::from_secs(6 * 3600)).await;
            }
        });
    }

    pub async fn manage(
        self: &Rc<Self>,
        method: &str,
        data: Value,
        owner: Option<u64>,
    ) -> Result<Value> {
        while !self.admin.loaded.get() {
            self.admin.initialized.notified().await;
        }
        if self.closing.get() {
            return Err(Error::Disconnected);
        }
        if method == "status" {
            return Ok(self.workers.borrow().status());
        }
        if method == "diagnostics" {
            let peers = self.peers.borrow();
            return Ok(json!({
                "peers":peers.len(),
                "components":peers.values().filter(|peer|peer.component).count(),
                "previews":self.admin.previews.borrow().len(),
            }));
        }
        if method == "list" {
            return Ok(package::list_installed(&self.installed().await?));
        }
        if self.admin.busy.replace(true) {
            return Err(Error::Busy);
        }
        struct Busy<'a>(&'a Cell<bool>);
        impl Drop for Busy<'_> {
            fn drop(&mut self) {
                self.0.set(false);
            }
        }
        let _busy = Busy(&self.admin.busy);
        self.admin
            .previews
            .borrow_mut()
            .retain(|_, p| p.created.elapsed() < Duration::from_secs(1800));
        if matches!(method, "stage_local" | "stage_url") {
            if self.admin.previews.borrow().len() >= 8 {
                return Err(Error::Busy);
            }
            let mut staged = timeout(
                Duration::from_secs(110),
                preview(self.options.clone(), method == "stage_url", &data),
            )
            .await
            .map_err(|_| Error::Timeout)??;
            if self.closing.get()
                || owner.is_some_and(|key| !self.peers.borrow().contains_key(&key))
            {
                return Err(Error::Disconnected);
            }
            staged.owner = owner;
            let result = staged.response.clone();
            self.admin
                .previews
                .borrow_mut()
                .insert(required(&result, "token")?.into(), staged);
            return Ok(result);
        }
        if method == "cancel" {
            self.admin.take_preview(required(&data, "token")?, owner)?;
            return Ok(json!({"ok":true}));
        }
        if !matches!(
            method,
            "commit"
                | "set_enabled"
                | "set_permissions"
                | "rollback"
                | "reload"
                | "uninstall"
                | "check_update"
        ) {
            return Err(method_unknown());
        }
        let staged = if method == "commit" {
            Some(
                self.admin
                    .take_preview(required(&data, "token")?, owner)?
                    .ok_or_else(|| Error::invalid("Install preview expired"))?,
            )
        } else {
            None
        };
        let id = match &staged {
            Some(p) => required(&p.response["manifest"], "id")?,
            None => required(&data, "plugin_id")?,
        }
        .to_owned();
        if !valid_plugin_id(&id) {
            return Err(denied());
        }
        let previous = self.installed().await?[&id].take();
        if method == "check_update" {
            return check_update(&id, &previous).await;
        }
        if method != "commit" && !previous.is_object() {
            return Err(Error::invalid("Plugin is not installed"));
        }
        if method == "set_permissions" {
            let grants = &data["permissions"];
            if !grants.is_object()
                || (previous["execution"] != "native"
                    && !grant_subset(grants, &previous["permissions"]))
            {
                return Err(denied());
            }
        }
        // Retire before publishing new grants. A failed transaction restarts
        // the original package with its own unchanged manifest and grants.
        if previous["execution"] == "managed" {
            let reason = match method {
                "set_enabled" if data["enabled"] != true => "disabled",
                "commit" => "update",
                "set_permissions" => "reload",
                _ => method,
            };
            self.stop_worker(&id, reason).await?;
        }
        if self.closing.get() {
            return Err(Error::Disconnected);
        }
        let home = self.options.home.clone();
        let operation = method.to_owned();
        let owner = id.clone();
        let result = spawn_blocking(move || {
            ensure_home(&home)?;
            edit(&home, &owner, &operation, &data, staged)
        })
        .await
        .map_err(failed_job)?;
        let active = result.as_ref().unwrap_or(&previous);
        if !self.closing.get()
            && !self.options.safe_mode
            && active["enabled"] == true
            && active["execution"] == "managed"
        {
            if let Err(error) = self.start_worker(&id, active) {
                self.record_fault(&id, "Worker failed to launch", true)
                    .await?;
                return Err(error);
            }
        }
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test(flavor = "current_thread")]
    async fn shutdown_during_update_suppresses_notifications_and_further_checks() {
        let closing = Cell::new(false);
        let mut checked = Vec::new();
        let mut published = Vec::new();
        let items = json!({"first":{}, "second":{}});
        scan_updates(
            items.as_object().unwrap().clone(),
            || closing.get(),
            async |id, _| {
                checked.push(id.to_owned());
                tokio::task::yield_now().await;
                closing.set(true);
                Ok(json!({"update_available":true, "latest_version":"2.0"}))
            },
            |id, _| published.push(id.to_owned()),
        )
        .await;
        assert_eq!(checked, vec!["first"]);
        assert!(published.is_empty());
    }
}
