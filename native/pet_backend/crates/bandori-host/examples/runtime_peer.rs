//! A controllable native endpoint for cross-process host tests. The harness
//! installs this example under each child executable name in a temporary root.
//! Only this test executable knows about the fixture directory or script files.
#![cfg_attr(windows, windows_subsystem = "windows")]
use anyhow::{bail, Context, Result};
use pet_ipc::{message, Queue};
use serde_json::{json, Value};
use std::{
    env,
    fs::{self, File},
    io::{self, BufRead, Write},
    path::{Path, PathBuf},
    process,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

fn flag(name: &str) -> Option<String> {
    let mut args = env::args();
    while let Some(arg) = args.next() {
        if arg == name {
            return args.next();
        }
    }
    None
}
fn line(out: &mut File, lane: &str, data: &str) -> Result<()> {
    writeln!(out, "{}", json!([lane, data]))?;
    out.flush()?;
    Ok(())
}
fn emit(input: &mut Option<Queue>, id: &str, msg: &str) -> Result<()> {
    if let Some(q) = input {
        q.publish(&message::encode(id, msg, "", "", true))?;
    } else {
        println!("{msg}");
        io::stdout().flush()?;
    }
    Ok(())
}
fn queue(path: &Path) -> Result<Queue> {
    Ok(Queue::attach(path, true)?)
}
fn main() -> Result<()> {
    let pid = process::id();
    let owner = env::var("BANDORI_PET_MAIN_PID")?.parse::<u32>()?;
    #[cfg(windows)]
    {
        let parent = pet_process::windows::open(owner)?;
        thread::spawn(move || {
            if pet_process::windows::wait(&parent) {
                process::exit(0);
            }
        });
    }
    let root = PathBuf::from(env::var_os("BANDORI_PET_DATA_DIR").context("data dir")?);
    let folder = root.join("fixture");
    let kind = if flag("--peer-id").is_some() {
        "settings"
    } else if flag("--commands").is_some() {
        "radial"
    } else if flag("--music-service").is_some() {
        "music"
    } else if env::args().any(|s| s == "--compact") {
        "compact"
    } else if env::args().any(|s| s == "--chat") {
        "chat"
    } else {
        "pet"
    };
    let mut log = File::create(folder.join(format!("{pid}.jsonl")))?;
    let id = flag("--peer-id").unwrap_or_else(|| format!("native-pet-{pid}"));
    let name = flag("--character").unwrap_or_default();
    let costume = flag("--costume").unwrap_or_default();
    let plan = |suffix: &str| folder.join(format!("{kind}.{suffix}")).is_file();
    line(
        &mut log,
        "start",
        &json!({
            "kind":kind,"args":env::args().skip(1).collect::<Vec<_>>(),
            "owner":env::var("BANDORI_PET_MAIN_PID")?,"id":id,
            "inherited_plugin_auth":env::var_os("BANDORI_PLUGIN_COMPONENT_TOKEN").is_some()
                || env::var_os("BANDORI_PLUGIN_RPC_TOKEN").is_some(),
            "audio_hints": [env::var("BANDORI_CHAT_SNDFILE_DLL").ok(),env::var("BANDORI_CHAT_PORTAUDIO_DLL").ok()]
        })
        .to_string(),
    )?;
    if plan("hang-once") && fs::remove_file(folder.join(format!("{kind}.hang-once"))).is_ok() {
        // A live process which has not yet registered. Only the owner can
        // detect this failed startup. Keep a finite watchdog for test aborts.
        thread::sleep(Duration::from_secs(90));
        bail!("registration watchdog expired");
    }
    if plan("fail") {
        bail!("requested fixture failure")
    }
    let mut lanes = Vec::new();
    let mut reliable = None;
    let mut normal = None;
    let mut pet = None;
    let mut register = String::new();
    let mut _level = None;
    match kind {
        "pet" | "settings" => {
            let [i, r, b, c] =
                pet_ipc::paths::main_queue_paths(&env::var("BANDORI_PET_IPC_SERVER_NAME")?)?;
            lanes.push(("control", queue(&c)?));
            lanes.push(("broadcast", queue(&b)?));
            normal = Some(queue(&i)?);
            reliable = Some(queue(&r)?);
            register = if kind == "pet" {
                format!("REGISTER\tPET\t{name}")
            } else {
                "REGISTER\tSETTINGS".into()
            };
            emit(&mut reliable, &id, &register)?;
            if kind == "pet" {
                pet = reliable.take();
                if !plan("unready") {
                    for (evt, data) in [
                        ("ready", json!({"pet_mode":"live2d"})),
                        ("presentation", json!({"visible":true,"pressed":false})),
                    ] {
                        let value = json!({"event":evt,"character":name,"costume":costume,"instance":id,"data":data});
                        emit(&mut pet, &id, &format!("NATIVE_EVENT\t{value}"))?;
                    }
                    let pos = json!({"character":name,"instance":id,"x":16,"y":28,"w":120,"h":180});
                    // First position follows REGISTER in the same queue. Later
                    // samples use the transient lane, as in the renderer.
                    emit(&mut pet, &id, &format!("PEER_POS\t{pos}"))?;
                }
            }
        }
        "radial" => {
            let path = flag("--commands").context("commands")?;
            lanes.push(("commands", queue(Path::new(&path))?));
            if !plan("unready") {
                println!("READY");
            }
        }
        "music" => {
            let path = flag("--music-service").context("music level")?;
            _level = Some(pet_ipc::level::LevelPublisher::create(Path::new(&path))?);
            if !plan("unready") {
                println!("READY");
            }
        }
        "chat" if plan("focus-ack") => println!(
            "{}",
            json!({"kind":"ready","compact":false,"focus_ack":true})
        ),
        _ if !plan("unready") => println!("{}", json!({"kind":"ready","compact":kind=="compact"})),
        _ => {}
    }
    let (tx, rx) = mpsc::sync_channel(32);
    if kind != "pet" {
        thread::spawn(move || {
            for msg in io::stdin().lock().lines().map_while(Result::ok) {
                if tx.send(Some(msg)).is_err() {
                    return;
                }
            }
            let _ = tx.send(None);
        });
    }
    let mut heartbeat = Instant::now();
    let mut seq = 0;
    let start = Instant::now();
    line(&mut log, "attached", kind)?;
    loop {
        #[cfg(unix)]
        {
            unsafe extern "C" {
                fn getppid() -> i32;
            }
            // SAFETY: POSIX getppid has no arguments or caller preconditions.
            if (unsafe { getppid() } as u32) != owner {
                return Ok(());
            }
        }
        if start.elapsed() > Duration::from_secs(90) {
            bail!("fixture watchdog")
        }
        let next = folder.join(format!("{pid}.{seq}.json"));
        if next.is_file() {
            let script: Vec<Value> = serde_json::from_slice(&fs::read(next)?)?;
            for cmd in script {
                let msg = cmd["line"].as_str().unwrap_or_default();
                let sender = cmd["sender"].as_str().unwrap_or(&id);
                match cmd["op"].as_str() {
                    Some("exit") => return Ok(()),
                    Some("crash") => bail!("requested crash"),
                    Some("split_utf8") => {
                        let offset = msg
                            .find(|c: char| !c.is_ascii())
                            .context("missing UTF-8 split point")?
                            + 1;
                        let mut stdout = io::stdout().lock();
                        let (head, tail) = msg.as_bytes().split_at(offset);
                        stdout.write_all(head)?;
                        stdout.flush()?;
                        thread::sleep(Duration::from_millis(20));
                        stdout.write_all(tail)?;
                        stdout.write_all(b"\n")?;
                        stdout.flush()?;
                    }
                    Some("fragment") => {
                        let mut stdout = io::stdout().lock();
                        for chunk in msg.as_bytes().chunks(3) {
                            stdout.write_all(chunk)?;
                            stdout.flush()?;
                            thread::sleep(Duration::from_millis(2));
                        }
                        stdout.write_all(b"\n")?;
                        stdout.flush()?;
                    }
                    Some("lossy") => emit(&mut normal, sender, msg)?,
                    Some("shared") if kind == "settings" => emit(&mut reliable, sender, msg)?,
                    _ => emit(&mut pet, sender, msg)?,
                }
            }
            line(&mut log, "script", &seq.to_string())?;
            seq += 1;
        }
        let mut done = false;
        if !plan("stalled") {
            for msg in rx.try_iter() {
                let Some(msg) = msg else {
                    done = true;
                    line(&mut log, "eof", "")?;
                    break;
                };
                line(&mut log, "stdin", &msg)?;
                if msg.contains("\"kind\":\"shutdown\"") {
                    done = true;
                }
            }
            for (lane, q) in &mut lanes {
                for raw in q.read()? {
                    let msg = message::decode_legacy(&raw);
                    if msg.exclude == id {
                        continue;
                    }
                    let data = &msg.line;
                    line(&mut log, lane, data)?;
                    if *lane == "commands" && !plan("noack") {
                        println!("ACK")
                    }
                    if matches!(data.as_str(), "SHUTDOWN" | "EXIT")
                        || (kind == "settings" && data == "CLOSE_SETTINGS")
                    {
                        done = true;
                    }
                    if let Some(frame) = data.strip_prefix("NATIVE_CONTROL\t") {
                        let control: Value = serde_json::from_str(frame)?;
                        if control["instance"] == id && control["command"] == "shutdown" {
                            done = true;
                        }
                    }
                }
            }
        }
        if done && !plan("ignore") {
            if kind == "chat" && (plan("slow-close") || plan("slow-hide") || plan("stuck-close")) {
                println!("{}", json!({"kind":"closing","exiting":!plan("slow-hide")}));
                io::stdout().flush()?;
                thread::sleep(Duration::from_millis(if plan("stuck-close") {
                    8000
                } else {
                    1900
                }));
            }
            if plan("slow") {
                thread::sleep(Duration::from_millis(400));
            }
            line(&mut log, "done", kind)?;
            return Ok(());
        }
        if !register.is_empty() && heartbeat.elapsed() > Duration::from_secs(1) && !plan("silent") {
            emit(
                if kind == "pet" {
                    &mut pet
                } else {
                    &mut reliable
                },
                &id,
                &register,
            )?;
            heartbeat = Instant::now();
        }
        thread::sleep(Duration::from_millis(5));
    }
}
