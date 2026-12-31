//! Offline migration probe used by tools/benchmarks/agent_differential.py.
//! No command provided to this program can start a network request.
use chrono::NaiveDate;
use pet_agent::{emotion, text, usage, PromptStore};
use serde_json::{json, Value};
use std::{
    env,
    hint::black_box,
    io::{self, BufRead, Write},
    path::PathBuf,
    time::Instant,
};

fn measure<T>(count: usize, mut operation: impl FnMut() -> T) -> Value {
    for _ in 0..3 {
        black_box(operation());
    }
    let mut samples = Vec::with_capacity(count);
    for _ in 0..count {
        let start = Instant::now();
        black_box(operation());
        samples.push(start.elapsed().as_secs_f64() * 1e3);
    }
    let mut ordered = samples.clone();
    ordered.sort_unstable_by(f64::total_cmp);
    json!({"median_ms":(ordered[(count-1)/2]+ordered[count/2])/2.0,
           "p95_ms":ordered[(95*count-1)/100], "samples_ms":samples})
}

fn benchmark(prompts: &PromptStore, n: usize) -> Value {
    let wire = "data: {\"choices\":[{\"delta\":{\"content\":\"x\"}}]}\n\n".repeat(4096)
        + "data: [DONE]\n\n";
    let mixed = "Hello, 世界! 🐈️ いろは. A_B 01234?\n".repeat(4096);
    let batch = "猫".repeat(32);
    let replay = |chunk| {
        let mut decoder = pet_llm::Decoder::new(false);
        let mut content = String::new();
        for slice in wire.as_bytes().chunks(chunk) {
            for delta in decoder.feed(slice).unwrap() {
                content.push_str(&delta.text);
            }
        }
        decoder.finish().unwrap();
        assert_eq!(content.len(), 4096);
        assert_eq!(decoder.output.text, content);
        content
    };
    let cfg = json!({"llm_api_url":"http://127.0.0.1:1/v1", "llm_model_id":"fixture"});
    let history = (0..40)
        .map(|i| json!({"role":if i%2==0{"user"}else{"assistant"},"content":batch}))
        .collect::<Vec<_>>();
    let context = || {
        let mut messages = vec![json!({"role":"system","content":prompts.system(&cfg,"kasumi")})];
        messages.extend(history.iter().cloned());
        usage::trim_history(&mut messages, 4096);
        messages
    };
    let messages = context();
    json!({
        "samples":n,
        "persona":measure(n,||{let md=prompts.markdown("kasumi");assert!(!md.is_empty());md}),
        "fragmented":measure(n,||{
            let mut output=String::new();
            for _ in 0..8192 {output.push_str(black_box(&batch));}
            assert_eq!(output.len(),8192*batch.len());
            output
        }),
        "replay_4096":measure(n,||replay(4096)),
        "replay_37":measure(n,||replay(37)),
        "estimate":measure(n,||usage::text(black_box(&mixed))),
        "context":measure(n,context),
        "request":measure(n,||{
            let ep=pet_llm::Endpoint::new(&cfg,false).unwrap();
            let req=ep.request(ep.body(messages.clone())).unwrap();
            serde_json::to_vec(req.body.as_ref().unwrap()).unwrap()
        })
    })
}

fn probe(prompts: &PromptStore, case: Value) -> Value {
    match case[0].as_str().expect("operation") {
        "prompt" => json!(prompts.system_on(
            &case[2],
            case[1].as_str().unwrap(),
            NaiveDate::parse_from_str(case[3].as_str().unwrap(), "%Y-%m-%d").unwrap()
        )),
        "emotion" => emotion::request("fixture", case[1].as_str().unwrap(), case[2] == true),
        "user_key" => json!(pet_agent::user_key(&case[1])),
        "relationship" => json!(pet_agent::relationship(
            &case[1],
            case[2].as_str().unwrap(),
            case[3].as_str().unwrap()
        )),
        "memory_system" => pet_agent::catalog()["MEMORY_EXTRACTOR_SYSTEM_PROMPT"].clone(),
        "actions" => json!(text::actions(case[1].as_str().unwrap())),
        "thinking" => json!(text::split_thinking(
            case[1].as_str().unwrap(),
            case[2].as_str().unwrap()
        )),
        "text" => json!(usage::text(case[1].as_str().unwrap())),
        "value" => json!(usage::value(&case[1])),
        "usage" => json!(usage::Usage::normalize(&case[1])),
        "merge" => {
            let mut total = usage::Usage::normalize(&case[1]);
            total.merge(usage::Usage::normalize(&case[2]));
            json!(total)
        }
        "summary" => json!(usage::summary(
            case[1].as_str().unwrap_or("zh_CN"),
            &case[2]
        )),
        "untracked" => {
            let mut estimate = usage::HistoryUsage::new(
                case[2].as_u64().unwrap_or_default(),
                case[3].as_u64().unwrap_or(1) as usize,
            );
            for m in case[1]
                .as_array()
                .unwrap()
                .iter()
                .rev()
                .filter(|m| m.is_object())
            {
                let decoded: Option<Value> = m["tool_trace_json"]
                    .as_str()
                    .and_then(|raw| serde_json::from_str(raw).ok());
                let trace = if m["tool_trace"].is_object() {
                    &m["tool_trace"]
                } else {
                    decoded.as_ref().unwrap_or(&Value::Null)
                };
                estimate.add(
                    m["role"].as_str().unwrap_or(""),
                    usage::value(&m["content"]),
                    m["reasoning_content"].as_str().unwrap_or(""),
                    trace["llm_usage"].is_object(),
                );
            }
            let mut result = json!(estimate.estimate);
            result["request_count"] = json!(estimate.requests);
            result
        }
        "messages" => json!(usage::messages(case[1].as_array().unwrap())),
        "body" => {
            let cfg = json!({"llm_api_url":case[2],"llm_model_id":case[3],"llm_api_key":"fixture","llm_enable_thinking":true});
            pet_llm::Endpoint::new(&cfg, false)
                .unwrap()
                .body_with_continuation(
                    case[1].as_array().unwrap().clone(),
                    case[4].as_str().unwrap_or(""),
                )
        }
        "bench" => benchmark(prompts, case[1].as_u64().unwrap().clamp(1, 10000) as usize),
        _ => panic!("unsupported fixture"),
    }
}

fn main() -> io::Result<()> {
    let root = PathBuf::from(env::args_os().nth(1).expect("pass a test checkout"));
    let prompts = PromptStore::new(root);
    let mut output = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let input = serde_json::from_str(&line?)?;
        serde_json::to_writer(&mut output, &probe(&prompts, input))?;
        writeln!(output)?;
    }
    output.flush()
}
