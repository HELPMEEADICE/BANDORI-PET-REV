use pet_db::{Database, Result};
use serde_json::json;

#[test]
fn chat_memory_and_external_domains() -> Result<()> {
    let d = Database::open(std::path::Path::new(":memory:"))?;
    let id = d.call(
        "create_conversation",
        &json!({"character":"灯🐈","user_key":"甲","title":"日本語"}),
    )?;
    d.call("add_message",&json!({"conversation_id":id,"role":"user","content":"中文 100%_\\","reasoning_content":"","attachments_json":"","tool_trace_json":""}))?;
    let records = d.call("search_chat_history", &json!({"keyword":"%_\\"}))?;
    assert_eq!(records["total"], 1);
    assert!(d.call("add_message",&json!({"conversation_id":id,"role":"bad","content":"x","reasoning_content":"","attachments_json":"","tool_trace_json":""})).is_err());
    let a = json!({"character":"灯🐈","user_key":"甲","kind":"note","content":"记忆"});
    assert_eq!(
        d.call("add_character_memory", &a)?,
        d.call("add_character_memory", &a)?
    );
    assert_eq!(
        d.call(
            "get_character_memories",
            &json!({"character":"灯🐈","user_key":"乙"})
        )?,
        json!([])
    );
    let event =
        json!({"event":{"platform":"qq","thread_id":"群","message_id":"1","content":"你好"}});
    assert_eq!(
        d.call("add_external_chat_message", &event)?["duplicate"],
        false
    );
    assert_eq!(
        d.call("add_external_chat_message", &event)?["duplicate"],
        true
    );
    assert_eq!(
        d.call("mark_external_chat_read", &json!({}))?["marked_read"],
        1
    );
    Ok(())
}

#[test]
fn extraction_is_atomic_and_character_first() -> Result<()> {
    let d = Database::open(std::path::Path::new(":memory:"))?;
    let mut a = json!({"character":"A","global_character":"G","user_key":"U","source_message_id":42,
        "outdated":[],"memories":[{"content":"old data"},{"scope":"user","content":"old data"}]});
    d.call("apply_memory_extraction", &a)?;
    let before = d.call("get_relationship_context", &a)?;
    assert_eq!(before["global_memories"][0]["source_message_id"], 42);
    a["outdated"] = json!(["OLD　Data"]);
    a["memories"] = json!([{"content":"replacement"},{"content":""}]);
    assert!(d.call("apply_memory_extraction", &a).is_err());
    assert_eq!(d.call("get_relationship_context", &a)?, before);
    a["memories"] = json!([{"content":"replacement"}]);
    d.call("apply_memory_extraction", &a)?;
    let after = d.call("get_relationship_context", &a)?;
    assert_eq!(after["global_memories"], before["global_memories"]);
    assert_eq!(after["memories"].as_array().unwrap().len(), 1);
    assert_eq!(after["memories"][0]["content"], "replacement");
    Ok(())
}
