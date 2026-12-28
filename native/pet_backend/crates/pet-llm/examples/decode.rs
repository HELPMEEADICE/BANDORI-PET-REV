//! Isolate SSE decoding and Rust delta assembly from sockets and PyO3.
use pet_llm::Decoder;
use std::{hint::black_box, time::Instant};

fn main() {
    let wire = "data: {\"choices\":[{\"delta\":{\"content\":\"x\"}}]}\n\n".repeat(4096)
        + "data: [DONE]\n\n";
    for step in [4096, 37] {
        let mut samples = vec![];
        for _ in 0..21 {
            let mut parser = Decoder::default();
            let start = Instant::now();
            for chunk in wire.as_bytes().chunks(step) {
                black_box(parser.feed(chunk).unwrap());
            }
            parser.finish().unwrap();
            samples.push(start.elapsed());
            assert_eq!(parser.output.text.len(), 4096);
        }
        samples.sort();
        println!(
            "chunk={step} bytes={} median_us={}",
            wire.len(),
            samples[10].as_micros()
        );
    }
}
