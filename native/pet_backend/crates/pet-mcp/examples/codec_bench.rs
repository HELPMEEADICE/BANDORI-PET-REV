//! Run with cargo run -p pet-mcp --release --example codec_bench.
//! Match tools/benchmark_mcp.py::protocol; no Python, process or network I/O.
use pet_mcp::{codec, sse};
use serde_json::{json, Value};
use std::{hint::black_box, time::Instant};

fn measure(size: usize, n: usize, mut action: impl FnMut()) -> Value {
    for _ in 0..n.min(2) {
        action();
    }
    let mut ms = Vec::with_capacity(3 * n);
    let mut trials = Vec::with_capacity(3);
    let start = Instant::now();
    for _ in 0..3 {
        let first = ms.len();
        for _ in 0..n {
            let now = Instant::now();
            action();
            ms.push(now.elapsed().as_secs_f64() * 1000.);
        }
        trials.push(ms[first..].iter().sum::<f64>() / n as f64);
    }
    let wall = start.elapsed().as_secs_f64();
    ms.sort_by(f64::total_cmp);
    let count = ms.len();
    let percentile = |p: usize| ms[(count * p).div_ceil(100) - 1];
    let rps = count as f64 / wall;
    json!({
        "n":count, "mean_ms":ms.iter().sum::<f64>() / count as f64,
        "p50_ms":percentile(50), "p95_ms":percentile(95), "p99_ms":percentile(99),
        "max_ms":ms[count-1], "rps":rps, "mib_s":size as f64 * rps / 1048576.,
        "wall_s":wall, "trial_mean_ms":trials, "samples_ms":ms
    })
}

fn main() {
    let mut rows = json!({});
    for size in [128, 1024, 10240, 102400, 1048576, 2097152] {
        let text = "x".repeat(size);
        let message = json!({"jsonrpc":"2.0","id":123,"result":text});
        // Keep framing fixtures byte-for-byte identical to json.dumps defaults.
        let payload = format!(r#"{{"jsonrpc": "2.0", "id": 123, "result": "{text}"}}"#);
        let n = if size < 102400 { 30 } else { 5 };

        rows[format!("json/{size}")] = measure(size, n, || {
            let wire = serde_json::to_vec(black_box(&message)).unwrap();
            assert_eq!(codec::parse_json(&wire).unwrap(), message);
        });
        for (kind, wire) in [
            ("ndjson", format!("{payload}\n")),
            (
                "length",
                format!("Content-Length: {}\r\n\r\n{payload}", payload.len()),
            ),
        ] {
            let count = if size < 1048576 { n } else { 1 };
            rows[format!("{kind}/{size}")] = measure(size, count, || {
                let mut decoder = codec::Decoder::default();
                let mut out = None;
                for chunk in black_box(wire.as_bytes()).chunks(4096) {
                    decoder.feed(chunk).unwrap();
                    out = decoder.next_message().unwrap();
                }
                assert_eq!(out.as_ref(), Some(&message));
                assert!(decoder.remaining().is_empty());
            });
        }
        let wire = format!("data: {payload}\n\n");
        rows[format!("sse_decode/{size}")] = measure(size, n, || {
            let mut decoder = sse::Decoder::default();
            decoder.feed(black_box(wire.as_bytes())).unwrap();
            assert_eq!(decoder.next_message().unwrap().as_ref(), Some(&message));
        });
    }
    println!(
        "{}",
        serde_json::to_string_pretty(&json!({"measurements":rows})).unwrap()
    );
}
