//! Same payloads and sample counts as docs/benchmarks/rpc.py.
use pet_plugin_rpc::{encode_message, event_message, FrameDecoder};
use serde_json::{json, Value};
use std::{hint::black_box, time::Instant};

fn measure<T>(count: usize, mut f: impl FnMut() -> T) -> f64 {
    let mut samples = [0.0; 5];
    black_box(f());
    for sample in &mut samples {
        let start = Instant::now();
        for _ in 0..count {
            black_box(f());
        }
        *sample = start.elapsed().as_secs_f64() * 1e6 / count as f64;
    }
    samples.sort_by(f64::total_cmp);
    (samples[2] * 1000.0).round() / 1000.0
}

fn main() -> Result<(), pet_plugin_rpc::Error> {
    let mut rows = json!({});
    let mut decoder = FrameDecoder::default();
    for size in [128, 1024, 16384, 262144, 2097152] {
        let mut message = event_message("test", json!(""));
        message["params"] = Value::String("a".repeat(size + 4 - encode_message(&message)?.len()));
        let frame = encode_message(&message)?;
        assert_eq!(frame.len(), size + 4);
        assert_eq!(decoder.feed(&frame)?, [message.clone()]);
        let count = ((4 << 20) / size).clamp(4, 5000);
        let batch_size = ((4 << 20) / size).min(32);
        let stream = frame.repeat(batch_size);
        rows[size.to_string()] = json!({
            "encode_us": measure(count,|| encode_message(&message)),
            "decode_us": measure(count,|| decoder.feed(&frame)),
            "batch_size": batch_size,
            "batch_decode_us": measure((count/batch_size).max(1),|| decoder.feed(&stream)),
        });
    }
    println!("{rows:#}");
    Ok(())
}
