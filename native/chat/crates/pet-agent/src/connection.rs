//! Settings probes accept an unsaved profile snapshot. They neither mutate
//! configuration nor send the profile itself to the model provider.
use crate::{
    string,
    transport::{configure, http_error, json_response},
    Result,
};
use pet_llm::{api_url, Endpoint, Event, Request};
use serde_json::{json, Value};
use std::time::Duration;

fn field<'a>(cfg: &'a Value, name: &str) -> &'a str {
    string(cfg.get(name).unwrap_or(&cfg[format!("llm_{name}")]))
}
fn timeout(cfg: &Value) -> Duration {
    Duration::from_millis(
        cfg["timeout_ms"]
            .as_u64()
            .unwrap_or(30_000)
            .clamp(1, 120_000),
    )
}

pub async fn test_connection(cfg: &Value) -> Result<()> {
    let timeout = timeout(cfg);
    let mut profile = json!({
        "llm_api_url":field(cfg,"api_url"),
        "llm_api_key":field(cfg,"api_key"),
        "llm_api_mode":field(cfg,"api_mode"),
        "llm_model_id":field(cfg,"model_id"),
    });
    loop {
        let ep = Endpoint::new(&profile, false)?;
        let body = if ep.responses {
            json!({"model":ep.model,"input":[{"role":"user","content":[{"type":"input_text","text":"Hi"}]}]})
        } else {
            json!({"model":ep.model,"messages":[{"role":"user","content":"Hi"}]})
        };
        let mut req = ep.request(body)?;
        configure(&mut req, timeout);
        match req.start()?.recv().await {
            Some(Event::Json(v)) => {
                let valid = if ep.responses {
                    !string(&v["id"]).is_empty()
                } else {
                    v["choices"].as_array().is_some_and(|a| !a.is_empty())
                };
                if valid {
                    return Ok(());
                }
                return Err("Unexpected response format".into());
            }
            Some(Event::Http(400 | 403 | 404 | 422, _)) if ep.responses => {
                profile["llm_api_mode"] = json!("chat_completions");
            }
            Some(Event::Http(status, _)) => return Err(http_error(status)),
            Some(Event::Error(e)) => return Err(e),
            _ => return Err("模型请求已取消".into()),
        }
    }
}

pub async fn list_models(cfg: &Value) -> Result<Vec<String>> {
    let url = api_url(field(cfg, "api_url"), "models")?;
    let mut req = Request::new(url.as_str(), None)?;
    let key = field(cfg, "api_key");
    if !key.is_empty() {
        req.headers
            .insert("Authorization".into(), format!("Bearer {key}"));
    }
    configure(&mut req, timeout(cfg));
    let result = json_response(req).await?;
    let mut ids = result["data"]
        .as_array()
        .ok_or("Unexpected response format")?
        .iter()
        .filter_map(|v| {
            v["id"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
        })
        .collect::<Vec<_>>();
    ids.sort();
    Ok(ids)
}
