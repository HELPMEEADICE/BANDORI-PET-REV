use serde_json::Value;
pub fn native_enabled(item: &Value) -> bool {
    item["execution"] == "native" && item["enabled"] == true
}

pub fn can_enable(item: &Value) -> bool {
    if !item.is_object() {
        return false;
    }
    let active = item["active_version"].as_str().unwrap_or_default();
    let scan = &item["versions"][active]["scan"];
    if scan.is_null() {
        return true;
    }
    if !scan.is_object()
        || (scan.get("blocked").is_some() && scan["blocked"] != false)
        || matches!(
            scan["signature"]["status"].as_str(),
            Some("invalid" | "unavailable")
        )
    {
        return false;
    }
    if let Some(findings) = scan.get("findings") {
        return findings.as_array().is_some_and(|items| {
            items
                .iter()
                .all(|entry| entry["blocking"].is_null() || entry["blocking"] == false)
        });
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn activation_respects_explicit_and_inferred_blocks() {
        let mut item = json!({"execution":"native","enabled":true,"active_version":"1","versions":{"1":{"scan":{}}}});
        assert!(native_enabled(&item));
        assert!(can_enable(&item));
        item["enabled"] = json!(false);
        assert!(!native_enabled(&item));
        for scan in [
            json!({"blocked":true}),
            json!({"blocked":false,"signature":{"status":"invalid"}}),
            json!({"findings":[{"blocking":true}]}),
            json!({"signature":{"status":"unavailable"}}),
        ] {
            item["versions"]["1"]["scan"] = scan;
            assert!(!can_enable(&item));
        }
    }
}
