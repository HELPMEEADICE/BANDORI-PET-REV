//! Measure the asynchronous Rust client without a Python host or PyO3.
//! From the repository root pass the Python interpreter and fixture script.
use pet_mcp::{CancellationToken, Client, Config};
use serde_json::{json, Value};
use std::{
    process::Stdio,
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    process::Command,
    time::timeout,
};

fn stats(size: usize, mut ms: Vec<f64>, elapsed: Duration) -> Value {
    ms.sort_by(f64::total_cmp);
    let n = ms.len();
    let percentile = |p: usize| ms[(n * p).div_ceil(100) - 1];
    let rps = n as f64 / elapsed.as_secs_f64();
    json!({"mean_ms":ms.iter().sum::<f64>()/n as f64,"p50_ms":percentile(50),
        "p95_ms":percentile(95),"p99_ms":percentile(99),"max_ms":ms[n-1],"rps":rps,
        "mib_s":rps*size as f64/1048576.0,"n":n})
}

async fn run(rows: &mut Value, key: &str, config: Config) {
    let client = Client::new(config);
    let token = CancellationToken::new();
    let start = Instant::now();
    client
        .request("initialize", json!({}), &token)
        .await
        .unwrap();
    rows[format!("{key}_init_ms")] = json!(start.elapsed().as_secs_f64() * 1000.);
    for size in [0, 128, 1024, 10240, 102400, 1048576, 2097152] {
        let data = "x".repeat(size);
        let n = if size == 0 {
            30
        } else if size < 102400 {
            100
        } else {
            7
        };
        let mut samples = Vec::with_capacity(3 * n);
        let mut elapsed = Duration::ZERO;
        for round in 0..=3 {
            let start = Instant::now();
            for _ in 0..if round == 0 { 2 } else { n } {
                let t = Instant::now();
                if size == 0 {
                    let page = client
                        .request("tools/list", json!({}), &token)
                        .await
                        .unwrap();
                    assert_eq!(page["tools"][0]["name"], "echo");
                } else {
                    let params = json!({"name":"echo","arguments":{"data":data}});
                    let reply = client.request("tools/call", params, &token).await.unwrap();
                    assert_eq!(reply["content"][0]["text"].as_str(), Some(data.as_str()));
                }
                if round > 0 {
                    samples.push(t.elapsed().as_secs_f64() * 1000.);
                }
            }
            if round > 0 {
                elapsed += start.elapsed();
            }
        }
        let name = if size == 0 {
            format!("{key}_list")
        } else {
            format!("{key}/{size}")
        };
        rows[name] = stats(size, samples, elapsed);
    }
    let start = Instant::now();
    client.close().await;
    rows[format!("{key}_close_ms")] = json!(start.elapsed().as_secs_f64() * 1000.);
}

#[tokio::main(worker_threads = 2)]
async fn main() {
    let mut args = std::env::args().skip(1);
    let python = args.next().expect("Python interpreter");
    let fixture = args.next().expect("path to tools/benchmark_mcp_server.py");
    let mut rows = json!({});
    run(
        &mut rows,
        "stdio",
        Config {
            command: python.clone(),
            args: vec!["-S".into(), fixture.clone()],
            max_concurrency: Some(128),
            ..Config::default()
        },
    )
    .await;
    let mut cmd = Command::new(python);
    #[cfg(windows)]
    cmd.creation_flags(0x08000000);
    let mut child = cmd
        .args(["-S", &fixture, "--http"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    let mut reader = BufReader::new(child.stdout.take().unwrap()).lines();
    let port: u16 = timeout(Duration::from_secs(10), reader.next_line())
        .await
        .unwrap()
        .unwrap()
        .unwrap()
        .parse()
        .unwrap();
    for key in ["http", "sse"] {
        run(
            &mut rows,
            key,
            Config {
                transport: "http".into(),
                url: format!("http://127.0.0.1:{port}/{key}"),
                ..Config::default()
            },
        )
        .await;
    }
    drop(child.stdin.take());
    assert!(timeout(Duration::from_secs(10), child.wait())
        .await
        .unwrap()
        .unwrap()
        .success());
    println!(
        "{}",
        serde_json::to_string_pretty(&json!({"measurements":rows})).unwrap()
    );
}
