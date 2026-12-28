//! MCP requests use integer or string IDs. Do not turn null, absent, and
//! zero into the same value when routing a JSON-RPC message.
use crate::{Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const VERSION: &str = "2025-06-18";

#[derive(Clone, Debug, Eq, Hash, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum Id {
    Number(i64),
    String(String),
}

pub fn request(id: Id, method: &str, params: Value) -> Value {
    let mut message = json!({"jsonrpc":"2.0", "id":id, "method":method});
    message["params"] = params;
    message
}

pub fn notification(method: &str, params: Value) -> Value {
    let mut message = json!({"jsonrpc":"2.0", "method":method});
    message["params"] = params;
    message
}

pub fn initialize(client_name: &str) -> Value {
    json!({
        "protocolVersion": VERSION,
        "capabilities": {},
        "clientInfo": {"name": client_name, "version": "1.0"},
    })
}

pub fn cancelled(id: Id, reason: &str) -> Value {
    notification(
        "notifications/cancelled",
        json!({"requestId":id, "reason":reason}),
    )
}

/// A server request can have the same ID as an outstanding client request.
pub fn response_id(message: &Value) -> Option<Id> {
    if message.get("method").is_some() {
        return None;
    }
    match message.get("id")? {
        Value::Number(n) => n.as_i64().map(Id::Number),
        Value::String(s) => Some(Id::String(s.clone())),
        _ => None,
    }
}

/// Validate after routing so a malformed reply fails only its own request.
/// Tool business errors (isError) belong to the result, not the RPC layer.
pub fn result(mut message: Value) -> Result<Value> {
    if message.get("jsonrpc").and_then(Value::as_str) != Some("2.0")
        || message.get("method").is_some()
    {
        return Err(Error::Protocol("Invalid JSON-RPC response"));
    }
    match message.get("id") {
        None => return Err(Error::Protocol("Missing JSON-RPC response ID")),
        Some(Value::Null) => return Err(Error::Protocol("Null JSON-RPC response ID")),
        Some(id) if id.is_string() || id.is_i64() => {}
        _ => return Err(Error::Protocol("Invalid JSON-RPC response ID")),
    }
    match (message.get("result"), message.get("error")) {
        (Some(_), None) => Ok(message["result"].take()),
        (None, Some(error))
            if error.get("code").is_some_and(Value::is_i64)
                && error.get("message").is_some_and(Value::is_string) =>
        {
            Err(Error::Rpc(message["error"].take()))
        }
        _ => Err(Error::Protocol("Invalid JSON-RPC result or error")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn id_domains_do_not_alias() {
        for id in [
            Id::Number(0),
            Id::Number(-9),
            Id::String("0".into()),
            Id::String("".into()),
        ] {
            let call = request(id.clone(), "tools/list", json!({}));
            assert_eq!(response_id(&call), None);
            let response = json!({"jsonrpc":"2.0","id":id,"result":null});
            assert_eq!(response_id(&response), Some(id.clone()));
            assert!(result(response).unwrap().is_null());
            let cancel = cancelled(id, "stop");
            assert_eq!(cancel["params"]["requestId"], call["id"]);
            assert!(cancel.get("id").is_none());
        }
        let mut absent = json!({"jsonrpc":"2.0","result":{}});
        assert_eq!(response_id(&absent), None);
        assert!(matches!(
            result(absent.clone()),
            Err(Error::Protocol("Missing JSON-RPC response ID"))
        ));
        for id in [Value::Null, json!(false), json!(1.5), json!([1])] {
            absent["id"] = id;
            assert_eq!(response_id(&absent), None);
            assert!(result(absent.clone()).is_err());
        }
    }

    #[test]
    fn preserve_error_data_and_tool_results() {
        let err = json!({"code":-32601,"message":"Unknown method","data":{"reason":"x"}});
        let mut failure = json!({"jsonrpc":"2.0","id":7,"error":err});
        assert!(matches!(result(failure.clone()), Err(Error::Rpc(value)) if value == err));
        failure["result"] = json!({});
        assert!(matches!(result(failure), Err(Error::Protocol(_))));
        let payload = json!({"isError":true,"structuredContent":{"message":"空"},"content":[{"type":"image"}]});
        assert_eq!(
            result(json!({"jsonrpc":"2.0","id":7,"result":payload})).unwrap(),
            payload
        );
        for bad in [
            json!({"jsonrpc":"2.0","id":7}),
            json!({"jsonrpc":"2.0","id":7,"error":{"message":"malformed"}}),
            json!({"jsonrpc":"1.0","id":7,"result":{}}),
            json!({"jsonrpc":"2.0","id":7,"method":"ping","result":{}}),
        ] {
            assert!(matches!(result(bad), Err(Error::Protocol(_))));
        }
    }
}
