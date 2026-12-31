//! Loopback only. The Python harness supplies fixed SSE frames and samples the
//! native process separately from the server / optional PyO3 adapter.
use pet_llm::{Decoder, Endpoint, Event, Request, Result};
use serde_json::{json, Value};
use std::{
    hint::black_box,
    io::{self, BufRead, Write},
    time::{Duration, Instant},
};

fn endpoint(port: u16, model: &str) -> Result<Endpoint> {
    Endpoint::new(
        &json!({"llm_api_url":format!("http://127.0.0.1:{port}/v1"),"llm_model_id":model}),
        false,
    )
}

fn prepare(port: u16, model: &str) -> Result<Request> {
    let ep = endpoint(port, model)?;
    ep.request(ep.body(vec![]))
}

fn milliseconds(start: Instant) -> f64 {
    start.elapsed().as_secs_f64() * 1000.0
}

async fn run(port: u16, model: &str) -> Result<f64> {
    let start = Instant::now();
    let mut response = prepare(port, model)?.start()?;
    let mut first = None;
    let mut cancelled = None;
    let mut received = 0;
    while let Some(event) = response.recv().await {
        match event {
            Event::Deltas(batch) => {
                received += batch.iter().map(|delta| delta.text.len()).sum::<usize>();
                if first.is_none() && received > 0 {
                    first = Some(milliseconds(start));
                    if model == "cancel" {
                        tokio::time::sleep(Duration::from_millis(20)).await;
                        cancelled = Some(Instant::now());
                        response.cancel.cancel();
                    }
                }
            }
            Event::Finished(output) => {
                let expected = match model {
                    "small" => 4096,
                    "pause" => 128,
                    _ => model.parse::<usize>().map_err(|_| "Invalid case")? * 1024,
                };
                if received == expected && output.text.len() == expected {
                    return first.ok_or_else(|| "No first token".into());
                }
                return Err("Truncated fixture".into());
            }
            Event::Cancelled => {
                return cancelled
                    .map(milliseconds)
                    .ok_or_else(|| "Unexpected cancellation".into())
            }
            _ => return Err("Fixture rejected".into()),
        }
    }
    Err("Missing terminal event".into())
}

fn median(mut samples: Vec<f64>) -> f64 {
    samples.sort_unstable_by(f64::total_cmp);
    (samples[(samples.len() - 1) / 2] + samples[samples.len() / 2]) / 2.0
}

fn timed<T>(n: usize, f: impl Fn() -> Result<T>) -> Result<f64> {
    let mut samples = Vec::with_capacity(n);
    for _ in 0..n {
        let start = Instant::now();
        black_box(f()?);
        samples.push(milliseconds(start));
    }
    Ok(median(samples))
}

async fn parallel(port: u16, workers: usize, requests: usize) -> Result<()> {
    let mut tasks = tokio::task::JoinSet::new();
    for i in 0..workers {
        tasks.spawn(async move {
            for _ in (i..requests).step_by(workers) {
                run(port, "10").await?;
            }
            Result::Ok(())
        });
    }
    while let Some(result) = tasks.join_next().await {
        result.map_err(|_| "Worker task failed")??;
    }
    Ok(())
}

async fn measure(port: u16) -> Result<Value> {
    run(port, "10").await?;
    let mut metrics = json!({
        "endpoint_us":timed(100,||endpoint(port,"10"))?*1000.0,
        "prepare_us":timed(100,||prepare(port,"10"))?*1000.0
    });
    for name in ["10", "100", "1024", "small", "pause", "cancel"] {
        let n = match name {
            "pause" => 9,
            "cancel" => 5,
            _ => 7,
        };
        let mut samples = Vec::with_capacity(n);
        for _ in 0..n {
            let start = Instant::now();
            let latency = run(port, name).await?;
            samples.push(if matches!(name, "pause" | "cancel") {
                latency
            } else {
                milliseconds(start)
            });
        }
        metrics[format!("{}_ms", if name == "pause" { "first" } else { name })] =
            json!(median(samples));
    }
    let small = "data: {\"choices\":[{\"delta\":{\"content\":\"x\"}}]}\n\n".repeat(4096)
        + "data: [DONE]\n\n";
    metrics["replay_bytes"] = json!(small.len());
    for step in [4096, 37] {
        let replay = || {
            let mut decoder = Decoder::new(false);
            let mut text = String::new();
            for chunk in small.as_bytes().chunks(step) {
                for delta in decoder.feed(chunk)? {
                    text.push_str(&delta.text);
                }
            }
            decoder.finish()?;
            if text.len() != 4096 || text != decoder.output.text {
                return Err("Replay mismatch".into());
            }
            Ok(text)
        };
        metrics[format!("replay_{step}_ms")] = json!(timed(7, replay)?);
    }
    for workers in [1, 5, 20] {
        parallel(port, workers, workers).await?;
        let start = Instant::now();
        parallel(port, workers, 100).await?;
        metrics[format!("rps_{workers}")] = json!(100.0 / start.elapsed().as_secs_f64());
    }
    Ok(metrics)
}

fn main() -> Result<()> {
    let port = std::env::args()
        .nth(1)
        .and_then(|p| p.parse::<u16>().ok())
        .filter(|&p| p > 0)
        .ok_or("Pass a local port")?;
    let rt = pet_llm::runtime()?;
    let mut output = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let result = match line.map_err(|_| "Command read failed")?.as_str() {
            "measure" => rt.block_on(measure(port))?,
            "sample" => {
                rt.block_on(run(port, "100"))?;
                json!(true)
            }
            _ => return Err("Invalid command".into()),
        };
        writeln!(output, "{result}")
            .and_then(|_| output.flush())
            .map_err(|_| "Result write failed")?;
    }
    Ok(())
}
