//! Disposable benchmark peer for tests/http_measure.py.
use pet_services::{Event, Services};
use serde_json::{json, Value};
use std::{
    io::{self, Read, Write},
    net::{Ipv4Addr, TcpStream},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let dir = std::env::current_dir()?;
    let source: Value = serde_json::from_slice(&std::fs::read(dir.join("config.json"))?)?;
    let port = u16::try_from(source["ai_status_port"].as_u64().ok_or("missing port")?)?;
    let token = source["ai_status_token"]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or("missing token")?;
    // Never enable timers or LAN integrations from the working directory.
    let isolated = tempfile::tempdir()?;
    let cfg = json!({"ai_status_port_enabled":true,"ai_status_token":token,"ai_status_port":port});
    let n = Arc::new(AtomicUsize::new(0));
    let count = n.clone();
    let mut services = Services::start(
        isolated.path().into(),
        isolated.path().into(),
        cfg,
        move |event| {
            if let Event::Broadcast(msg, permit) = event {
                if permit.valid() && msg.starts_with("AI_EVENT\t") {
                    count.fetch_add(1, Ordering::Relaxed);
                }
            }
            true
        },
    )?;
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if let Ok(mut socket) = TcpStream::connect((Ipv4Addr::LOCALHOST, port)) {
            socket.set_read_timeout(Some(Duration::from_secs(2)))?;
            socket.write_all(b"GET /health HTTP/1.0\r\n\r\n")?;
            let mut response = String::new();
            socket.read_to_string(&mut response)?;
            if response.contains("BandoriPet AI status port") {
                break;
            }
        }
        if Instant::now() >= deadline {
            return Err("listener timeout".into());
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    println!("ready");
    io::stdout().flush()?;
    io::stdin().read_line(&mut String::new())?;
    services.shutdown();
    println!("{}", n.load(Ordering::Relaxed));
    Ok(())
}
