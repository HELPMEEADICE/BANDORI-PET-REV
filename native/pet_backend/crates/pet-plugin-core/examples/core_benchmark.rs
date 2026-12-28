//! Run with cargo run --release -p pet-plugin-core --example core_benchmark
use pet_plugin_core::{permission_allowed, EventRouter, Manifest};
use serde_json::json;
use std::{hint::black_box, time::Instant};

fn median_ns<T>(runs: u32, mut action: impl FnMut() -> T) -> f64 {
    let mut ns = [0u128; 7];
    for _ in 0..100 {
        black_box(action());
    }
    for sample in &mut ns {
        let start = Instant::now();
        for _ in 0..runs {
            black_box(action());
        }
        *sample = start.elapsed().as_nanos();
    }
    ns.sort_unstable();
    ns[3] as f64 / f64::from(runs)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let grants = json!({"config":{"read":true},"events":{"observe":["chat.*"]}});
    let manifest = json!({"schema_version":1,"id":"com.example.demo","name":"Demo","version":"1.0.0","api":">=1,<2","app":">=1","language":"python","entrypoints":{"worker":"main.py"},"permissions":grants});
    let bytes = serde_json::to_vec(&manifest)?;
    let parse = || Manifest::from_bytes(black_box(&bytes), "2.0", "windows", "amd64");
    parse()?;
    assert!(permission_allowed(&grants, "config.read"));
    let mut rows = vec![];
    for count in [10, 100, 1000] {
        let mut router = EventRouter::default();
        for i in 0..count {
            router.subscribe(
                &format!("com.example.{i}"),
                "watch",
                "chat.tick",
                i % 11,
                i as u64,
            );
        }
        assert_eq!(router.subscriptions("chat.tick").len(), count as usize);
        rows.push(json!({"subscriptions":count,"snapshot_ns":median_ns(10_000,||router.subscriptions(black_box("chat.tick")))}));
    }
    let output = json!({
        "os": std::env::consts::OS, "architecture":std::env::consts::ARCH,
        "samples":7, "warmup_calls":100,
        "permission_ns":median_ns(100_000,||permission_allowed(black_box(&grants),black_box("config.read"))),
        "manifest_from_bytes_ns":median_ns(10_000,parse),
        "event_router":rows
    });
    println!("{}", serde_json::to_string_pretty(&output)?);
    Ok(())
}
