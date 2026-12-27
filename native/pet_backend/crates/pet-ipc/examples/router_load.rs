//! Replay native v1 traffic against a real router. See tools/benchmarks/router_benchmark.py.
//! Independent queue handles and threads share an Instant clock, not IPC payloads.
use pet_ipc::{Envelope, Queue};
use serde_json::json;
use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

fn publish(queue: &mut Queue, sender: &str, line: String, reliable: bool) -> Result<Instant> {
    let raw = serde_json::to_string(&Envelope {
        sender: sender.into(),
        line,
        reliable,
        ..Default::default()
    })?;
    let sent = Instant::now();
    queue.publish(&raw)?;
    Ok(sent)
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    if args.len() != 8 {
        return Err(
            "usage: router_load <in> <reliable-in> <out> <control> <pets> <hz> <seconds>".into(),
        );
    }
    let pets: usize = args[5].parse()?;
    let hz: usize = args[6].parse()?;
    let seconds: usize = args[7].parse()?;
    if !(1..=16).contains(&pets)
        || !(1..=1000).contains(&hz)
        || !(1..=120).contains(&seconds)
        || pets * hz * seconds > 250_000
    {
        return Err("invalid load parameters".into());
    }

    let attach = |index: usize| Queue::attach(Path::new(&args[index]), true);
    let (mut inbound, mut reliable) = (attach(1)?, attach(2)?);
    let (mut outbound, mut control) = (attach(3)?, attach(4)?);
    let register = |queue: &mut Queue| -> Result<()> {
        publish(queue, "chat-load", "REGISTER\tCHAT\trole0".into(), true)?;
        for i in 0..pets {
            publish(
                queue,
                &format!("pet-{i}"),
                format!("REGISTER\tPET\trole{i}"),
                true,
            )?;
        }
        Ok(())
    };
    register(&mut reliable)?;
    thread::sleep(Duration::from_millis(100));

    let mut sent = HashMap::new();
    let done = AtomicBool::new(false);
    let (observed, polls, elapsed) = thread::scope(|scope| -> Result<_> {
        let receiver = scope.spawn(|| -> Result<_> {
            let mut observed = Vec::new();
            let mut polls = 0;
            loop {
                let final_read = done.load(Ordering::Acquire);
                for queue in [&mut outbound, &mut control] {
                    let batch = queue.read()?;
                    let now = Instant::now();
                    for raw in batch {
                        let envelope: Envelope = serde_json::from_str(&raw)?;
                        observed.push((envelope.line, now));
                    }
                }
                polls += 1;
                if final_read {
                    return Ok((observed, polls));
                }
                thread::sleep(Duration::from_millis(1));
            }
        });
        let start = Instant::now();
        let mut send = || -> Result<_> {
            for n in 1..=hz * seconds {
                if n % (hz * 3) == 0 {
                    register(&mut reliable)?;
                }
                let lip = if n == hz * seconds {
                    "LIP\trole0\t0.000\t0.000".into()
                } else {
                    format!("LIP\trole0\t0.{n:06}\t0.220")
                };
                let when = publish(&mut inbound, "chat-load", lip.clone(), false)?;
                sent.insert(lip, when);
                for i in 0..pets {
                    let id = format!("pet-{i}");
                    let pos = format!(
                        "PEER_POS\t{}",
                        json!({
                            "character":format!("role{i}"),"instance":id,"x":n,"y":50,"w":400,"h":600,
                            "scale":1.25,"output_origin":[-1920,0]
                        })
                    );
                    let when = publish(&mut inbound, &id, pos.clone(), false)?;
                    sent.insert(pos, when);
                }
                if n % hz == 0 {
                    let cmd = format!(
                        "NATIVE_CONTROL\t{}",
                        json!({
                            "character":"role0","command":"status","request":n
                        })
                    );
                    let when = publish(&mut reliable, "chat-load", cmd.clone(), true)?;
                    sent.insert(cmd, when);
                }
                let due = Duration::from_secs_f64(n as f64 / hz as f64);
                thread::sleep(due.saturating_sub(start.elapsed()));
            }
            let elapsed = start.elapsed();
            thread::sleep(Duration::from_millis(150));
            Ok(elapsed)
        };
        let result = send();
        done.store(true, Ordering::Release);
        let (observed, polls) = receiver.join().map_err(|_| "receiver panicked")??;
        Ok((observed, polls, result?))
    })?;

    let total = sent.len();
    let mut samples = Vec::new();
    let mut unexpected = 0;
    let mut reliable_received = 0;
    for (line, arrived) in observed {
        if let Some(when) = sent.remove(&line) {
            if line.starts_with("NATIVE_CONTROL\t") {
                reliable_received += 1;
            } else {
                samples.push(arrived.duration_since(when).as_secs_f64() * 1e6);
            }
        } else {
            unexpected += 1;
        }
    }
    if samples.is_empty() {
        return Err("no realtime traffic received".into());
    }
    samples.sort_unstable_by(f64::total_cmp);
    let percentile = |p: usize| samples[(samples.len() * p).div_ceil(100) - 1];
    println!(
        "{}",
        json!({
            "sent":total, "received":total-sent.len(), "seconds": elapsed.as_secs_f64(),
            "throughput":(total-sent.len()) as f64 / elapsed.as_secs_f64(),
            "p50_us":percentile(50), "p95_us":percentile(95), "p99_us":percentile(99),
            "receiver_polls":polls, "unexpected":unexpected, "reliable_sent":seconds,
            "reliable_lost":seconds-reliable_received, "realtime_lost_or_coalesced":sent.len()-(seconds-reliable_received),
            "output_drops":outbound.dropped_messages(), "control_drops":control.dropped_messages()
        })
    );
    Ok(())
}
