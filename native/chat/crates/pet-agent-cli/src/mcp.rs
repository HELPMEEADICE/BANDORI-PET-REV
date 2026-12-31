//! Synchronous, single-flight MCP stdio servers. The same bounded decoder
//! used by pet-mcp accepts JSON Lines and legacy Content-Length frames.
use crate::{ai_event, filesystem::Filesystem, publish, read_catalog, root, Result};
use pet_mcp::codec::{Decoder, Frame};
use serde_json::{json, Value};
use std::{
    io::{Read, Write},
    path::Path,
};

pub enum Server {
    Pet,
    Files(Filesystem),
}

impl Server {
    fn name(&self) -> &'static str {
        match self {
            Self::Pet => "BandoriPet",
            Self::Files(_) => "BandoriPet Readonly Filesystem",
        }
    }
    fn tools(&self) -> Value {
        serde_json::from_str(match self {
            Self::Pet => include_str!("bandori-tools.json"),
            Self::Files(_) => include_str!("filesystem-tools.json"),
        })
        .expect("embedded MCP tool schema")
    }
    fn call(&self, name: &str, args: &Value) -> Result<String> {
        if let Self::Files(files) = self {
            return files.call(name, args);
        }
        match name {
            "bandori_health" => Ok("BandoriPet MCP server is running.".into()),
            "bandori_list_characters" => Ok(characters(&root()?).to_string()),
            "bandori_pet_action" => {
                let character = token(&args["character"])?;
                let action = token(&args["action"])?;
                publish(&format!("ACTION\t{character}\t{action}"))?;
                Ok(format!("Triggered action {action} for {character}."))
            }
            "bandori_lip_sync" => {
                let character = token(&args["character"])?;
                let level = args["level"]
                    .as_f64()
                    .or_else(|| args["level"].as_str()?.parse().ok())
                    .filter(|n| n.is_finite())
                    .unwrap_or_default()
                    .clamp(0., 1.);
                publish(&format!("LIP\t{character}\t{level:.3}"))?;
                Ok(format!("Lip-sync level set for {character}."))
            }
            "bandori_ai_event" => {
                let mut event = json!({
                    "state":args["state"].as_str().filter(|s|!s.is_empty()).unwrap_or("stream"),
                    "title":args["title"].as_str().unwrap_or_default(),
                    "text":args["text"].as_str().unwrap_or_default(),
                });
                for key in ["character", "action"] {
                    if let Some(v) = args[key].as_str().map(str::trim).filter(|v| !v.is_empty()) {
                        event[key] = json!(v);
                    }
                }
                ai_event(&event)?;
                Ok("AI event published.".into())
            }
            _ => Err(format!("Unknown tool: {name}")),
        }
    }
    fn handle(&self, msg: &Value) -> Option<Value> {
        let id = &msg["id"];
        let error = |code: i32, message: &str| {
            Some(json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}}))
        };
        if !msg.is_object() {
            return error(-32600, "Invalid request");
        }
        let result = match msg["method"].as_str().unwrap_or_default() {
            "initialize" => json!({
                "protocolVersion":"2025-06-18","capabilities":{"tools":{}},
                "serverInfo":{"name":self.name(),"version":"1.0"},
            }),
            "notifications/initialized" => return None,
            "tools/list" => json!({"tools":self.tools()}),
            "tools/call" => {
                let params = &msg["params"];
                let result = self.call(
                    params["name"].as_str().unwrap_or_default(),
                    &params["arguments"],
                );
                let failed = result.is_err();
                let output = result.unwrap_or_else(|e| e);
                json!({"content":[{"type":"text","text":output}],"isError":failed})
            }
            other => return error(-32601, &format!("Unknown method: {other}")),
        };
        Some(json!({"jsonrpc":"2.0","id":id,"result":result}))
    }
    pub fn run(&self, mut input: impl Read, mut output: impl Write) -> Result<()> {
        let mut decoder = Decoder::default();
        let mut buf = [0; 8192];
        loop {
            let n = match input.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => n,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => return Err("MCP input failed".into()),
            };
            decoder.feed(&buf[..n]).map_err(|_| "MCP input too large")?;
            while let Some(frame) = decoder.next_frame().map_err(|_| "Invalid MCP frame")? {
                let reply = match frame {
                    Frame::Message(msg) => self.handle(&msg),
                    Frame::InvalidJson => Some(
                        json!({"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"Invalid MCP JSON"}}),
                    ),
                };
                if let Some(reply) = reply {
                    writeln!(output, "{reply}")
                        .and_then(|_| output.flush())
                        .map_err(|_| "MCP output failed")?;
                }
            }
        }
        decoder.finish().map_err(|_| "Incomplete MCP frame")?;
        Ok(())
    }
}

fn token(v: &Value) -> Result<&str> {
    v.as_str()
        .map(str::trim)
        .filter(|v| !v.is_empty() && !v.chars().any(char::is_control))
        .ok_or_else(|| "Invalid character or action".into())
}
fn characters(root: &Path) -> Value {
    let mut rows = vec![];
    let mut names = serde_json::Map::new();
    for file in ["outfit.json", "revue_starlight_outfit.json"] {
        if let Some(items) = read_catalog(root, file)["characters"].as_object() {
            names.extend(items.clone());
        }
    }
    for file in ["band.json", "revue_starlight_band.json"] {
        for band in read_catalog(root, file)["bands"]
            .as_array()
            .into_iter()
            .flatten()
        {
            for item in band["characters"].as_array().into_iter().flatten() {
                let key = item
                    .as_str()
                    .or_else(|| item["id"].as_str())
                    .or_else(|| item["key"].as_str())
                    .unwrap_or_default()
                    .trim();
                if key.is_empty() {
                    continue;
                }
                let name = item["display"]
                    .as_str()
                    .or_else(|| item["name"].as_str())
                    .or_else(|| names.get(key)?["display"].as_str())
                    .unwrap_or(key)
                    .trim();
                rows.push(
                    json!({"key":key,"name":name,"band":band["id"].as_str().unwrap_or_default()}),
                );
            }
        }
    }
    Value::Array(rows)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn malformed_json_reports_once_and_preserves_the_next_request() {
        let mut output = Vec::new();
        Server::Pet.run(&b"\ninvalid\nContent-Length: 2\r\n\r\nzz{\"id\":1,\"method\":\"tools/list\"}\n"[..], &mut output).unwrap();
        let rows = std::str::from_utf8(&output)
            .unwrap()
            .lines()
            .map(|s| serde_json::from_str::<Value>(s).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(rows.len(), 3);
        for row in &rows[..2] {
            assert_eq!(row["error"]["code"], -32603);
            assert!(row["id"].is_null());
        }
        assert_eq!(rows[2]["id"], 1);
        assert!(rows[2]["result"]["tools"].is_array());
    }
    #[test]
    fn supports_legacy_framing_and_json_lines() {
        let init = json!({"method":"initialize","id":"会话"}).to_string();
        let input = format!(
            "Content-Length: {}\r\n\r\n{}\n{}\n{}\n",
            init.len(),
            init,
            json!({"method":"notifications/initialized"}),
            json!({"method":"tools/call","id":2,"params":{"name":"bandori_health"}})
        );
        let mut output = Vec::new();
        Server::Pet.run(input.as_bytes(), &mut output).unwrap();
        let rows = std::str::from_utf8(&output)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["id"], "会话");
        assert_eq!(rows[0]["result"]["protocolVersion"], "2025-06-18");
        assert_eq!(
            rows[1]["result"]["content"][0]["text"],
            "BandoriPet MCP server is running."
        );
    }
    #[test]
    fn schemas_and_line_boundaries() {
        assert_eq!(Server::Pet.tools().as_array().unwrap().len(), 5);
        assert!(Server::Pet
            .call(
                "bandori_pet_action",
                &json!({"character":"a","action":"x\nEXIT"})
            )
            .is_err());
        assert!(Server::Pet
            .run(b"Content-Length: 999999999\r\n\r\n".as_slice(), Vec::new())
            .is_err());
    }
}
