//! Private integration-test driver for the real Rust plugin supervisor.
//! The test process supplies its own disposable plugin directory, executables,
//! and fake application state. Only the fixture's stdin/stdout pipes carry
//! credentials. No test hooks or privileged methods are added to the RPC API.
use pet_plugin_host::{PluginHost, PluginOptions};
use serde_json::{json, Value};
use std::{
    error::Error,
    io::{self, BufRead, IsTerminal, Write},
    path::PathBuf,
    sync::{Arc, Mutex},
    time::Duration,
};

fn respond(value: Value) -> io::Result<()> {
    let mut output = io::stdout().lock();
    writeln!(output, "{value}")?;
    output.flush()
}

fn main() -> Result<(), Box<dyn Error>> {
    if io::stdin().is_terminal() || io::stdout().is_terminal() {
        return Err("Expected test driver pipes".into());
    }
    let mut input = io::stdin().lock().lines();
    let setup: Value = serde_json::from_str(&input.next().ok_or("No setup")??)?;
    let path = |name: &str| PathBuf::from(setup[name].as_str().unwrap_or_default());
    let home = path("home");
    if !home.is_absolute() || !home.join(".plugin-host-test").is_file() {
        return Err("Expected an isolated test directory".into());
    }
    let options = PluginOptions {
        home,
        app_version: setup["app_version"]
            .as_str()
            .ok_or("No app version")?
            .into(),
        safe_mode: setup["safe_mode"] == true,
        wasm_worker: path("wasm"),
        lua_worker: path("lua"),
        python_worker: path("python"),
        python_args: vec![setup["script"].as_str().ok_or("No worker script")?.into()],
    };
    let calls = Arc::new(Mutex::new(Vec::new()));
    let history = calls.clone();
    let config = setup["config"].clone();
    let mut host = PluginHost::start(options, move |method, params| {
        history
            .lock()
            .map_err(|_| "History lock")?
            .push(json!([method, params]));
        Ok(match method {
            "config.get" => config
                .get(params["key"].as_str().unwrap_or_default())
                .unwrap_or(&params["default"])
                .clone(),
            "config.set" => json!({"ok":config["_save_failed"]!=true}),
            "native.ipc" => {
                json!({"session":"test-only","peers":{"fixture":{"character":"愛音","kind":"pet","shutdown_announced":false}}})
            }
            "native.models" => json!({"fixture":[{"id":"default","path":"example.model3.json"}]}),
            "models.list" => {
                json!([{"character":"fixture","costume":"default","path":"example.model3.json"}])
            }
            "reminders.reload" => Value::Bool(false),
            _ => json!({"ok":true}),
        })
    })?;
    let environment = host
        .component_env()
        .into_iter()
        .map(|(key, value)| (key.to_owned(), Value::String(value.to_owned())))
        .collect();
    respond(Value::Object(environment))?;
    let client = host.client();
    for line in input {
        let mut command: Value = serde_json::from_str(&line?)?;
        let method = command["method"]
            .as_str()
            .ok_or("Missing method")?
            .to_owned();
        if method == "shutdown" {
            break;
        }
        let response = if method == "history" {
            json!({"result": *calls.lock().map_err(|_| "History lock")?})
        } else {
            let timeout = Duration::from_millis(command["timeout_ms"].as_u64().unwrap_or(30_000));
            match client.request(&method, command["params"].take(), timeout) {
                Ok(value) => json!({"result":value}),
                Err(e) => json!({"error":{"code":e.code(),"message":e.to_string()}}),
            }
        };
        respond(response)?;
    }
    host.shutdown();
    host.shutdown();
    Ok(())
}
