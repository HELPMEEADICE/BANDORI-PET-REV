use super::*;

fn module(body: &str) -> String {
    format!(
        r#"(module
        (import "bandori" "call" (func $call (param i32 i32 i32 i32) (result i32)))
        (memory (export "memory") 1)
        (data (i32.const 1024) "null")
        (func (export "bandori_alloc") (param i32) (result i32) i32.const 4096)
        (func (export "bandori_free") (param i32 i32)
            i32.const 0 i32.const 0 i32.load i32.const 1 i32.add i32.store)
        (func (export "bandori_handle") (param i32 i32) (result i64)
            {body}
            i64.const 0x40000000004))"#
    )
}

fn compile(src: &str) -> Result<Guest> {
    Guest::new(&wat::parse_str(src).unwrap())
}

#[test]
fn validates_without_running_guest_and_releases_both_buffers() {
    let mut guest = compile(&module("")).unwrap();
    let input = json!({"type":"callback", "payload":"聊天"});
    assert_eq!(guest.memory.data(&guest.store)[0], 0);
    assert_eq!(guest.invoke(input.clone()).unwrap(), Value::Null);
    let bytes = serde_json::to_vec(&input).unwrap();
    assert_eq!(
        &guest.memory.data(&guest.store)[4096..4096 + bytes.len()],
        bytes
    );
    assert_eq!(guest.memory.data(&guest.store)[0], 2);
    assert_eq!(guest.invoke(input).unwrap(), Value::Null);
    assert_eq!(guest.memory.data(&guest.store)[0], 4);
}

#[test]
fn rejects_malformed_modules_wasi_start_and_invalid_exports() {
    assert!(Guest::new(b"(module)").is_err());
    assert!(Guest::new(b"\0asm\x01\0\0\0").is_err());
    let source = module("");
    for invalid in [
        source.replace(
            r#""bandori" "call""#,
            r#""wasi_snapshot_preview1" "fd_write""#,
        ),
        source.replace("(memory", "(func $start) (start $start) (memory"),
        source.replace(r#""memory""#, r#""hidden_memory""#),
        source.replace("bandori_handle", "not_handle"),
        source.replace("(param i32 i32) (result i64)", "(param i32) (result i64)"),
        source.replace("bandori_alloc", "not_alloc"),
        source.replace("bandori_free", "not_free"),
        source.replace(r#"(export "memory") 1"#, r#"(export "memory") 1025"#),
        source.replace("(memory", "(table 65537 funcref) (memory"),
    ] {
        assert!(
            compile(&invalid).is_err(),
            "unexpectedly accepted {invalid}"
        );
    }
}

#[test]
fn enforces_memory_and_execution_budgets() {
    for body in [
        "i32.const 1024 memory.grow drop",
        "(loop $forever br $forever)",
        "unreachable",
    ] {
        let mut guest = compile(&module(body)).unwrap();
        assert!(guest.invoke(Value::Null).is_err(), "{body}");
    }
}

#[test]
fn invalid_output_is_never_freed_or_exposed() {
    for body in [
        "i64.const 0 return",                  // empty result
        "i64.const 0x40000200001 return",      // > 2 MiB
        "i64.const 0xffff00000004 return",     // outside memory
        "i64.const 0x100000000004 return",     // aliases the input
        "i64.const 0x40000000003 return",      // truncated JSON
        "i64.const 0xffffffff00000001 return", // negative pointer
    ] {
        let mut guest = compile(&module(body)).unwrap();
        assert!(guest.invoke(Value::Null).is_err(), "{body}");
        assert_eq!(guest.memory.data(&guest.store)[0], 0);
    }
}

#[test]
fn rejects_control_plane_calls_without_contacting_supervisor() {
    let mut guest = compile(&module(
        "i64.const 0x200000000000
         local.get 0 local.get 1 i32.const 8192 i32.const 512 call $call
         i64.extend_i32_u i64.or return",
    ))
    .unwrap();
    for method in [
        "auth",
        "plugin.ready",
        "plugin.fault",
        "component.plugins.commit",
        "component.plugin.call",
    ] {
        let response = guest.invoke(json!({"method":method, "params":{}})).unwrap();
        assert_eq!(response["error"]["code"], "method_not_found");
    }
}

#[test]
fn bounds_host_call_buffers_and_count_even_for_denied_methods() {
    let denied = json!({"method":"auth", "params":{}});
    let call = "local.get 0 local.get 1 i32.const 8192 i32.const 512 call $call drop ";
    let mut guest = compile(&module(&call.repeat(MAX_CALLS))).unwrap();
    guest.invoke(denied.clone()).unwrap();
    guest.invoke(denied.clone()).unwrap();
    let mut guest = compile(&module(&call.repeat(MAX_CALLS + 1))).unwrap();
    assert!(guest.invoke(denied.clone()).is_err());
    for body in [
        "local.get 0 local.get 1 i32.const 8192 i32.const 1 call $call drop",
        "local.get 0 local.get 1 i32.const -1 i32.const 512 call $call drop",
        "i32.const -1 local.get 1 i32.const 8192 i32.const 512 call $call drop",
        "local.get 0 i32.const -1 i32.const 8192 i32.const 512 call $call drop",
    ] {
        assert!(compile(&module(body))
            .unwrap()
            .invoke(denied.clone())
            .is_err());
    }
    for invalid in [Value::Null, json!({}), json!({"method":"auth","params":[]})] {
        assert!(compile(&module(call)).unwrap().invoke(invalid).is_err());
    }
}
