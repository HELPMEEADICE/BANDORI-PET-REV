use super::*;
use std::cell::RefCell;

#[test]
fn example_sdk_and_callback_routing() {
    let root =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../examples/plugins/lua_managed");
    let registrations = Rc::new(RefCell::new(Vec::new()));
    let calls = registrations.clone();
    let guest = Guest::activate(
        &root,
        Path::new("main.lua"),
        "example.lua",
        move |method, data| {
            calls.borrow_mut().push((method.to_owned(), data));
            Ok(Value::Null)
        },
    )
    .unwrap();
    let find = |name, field| {
        registrations
            .borrow()
            .iter()
            .find(|(m, _)| m == name)
            .unwrap()
            .1
            .get(field)
            .and_then(Value::as_str)
            .unwrap()
            .to_owned()
    };
    let event = find("events.subscribe", "subscription_id");
    assert_eq!(
        guest.invoke(&event, &json!({"text":"你好"})).unwrap()["patch"]["text"],
        "你好 [Lua plugin]"
    );
    let cmd = find("commands.register", "registration_id");
    assert_eq!(
        guest.invoke(&cmd, &json!({"arguments":"abc"})).unwrap()["text"],
        "Lua plugin received: abc"
    );
    let tool = find("tools.register", "registration_id");
    assert_eq!(
        guest.invoke(&tool, &json!({"x":1})).unwrap(),
        json!({"stored_waves":0,"arguments":{"x":1}})
    );
    guest.deactivate("shutdown").unwrap();
    assert_eq!(registrations.borrow().last().unwrap().0, "log.write");
}

#[test]
fn bytecode_paths_and_nonlocal_modules_are_denied() {
    let root = tempfile::tempdir().unwrap();
    let entry = Path::new("main.lua");
    fs::write(root.path().join(entry), b"\x1bLJ\x02").unwrap();
    assert!(Guest::validate(root.path(), entry).is_err());
    assert!(Guest::validate(
        root.path(),
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("src/sdk.lua")
            .as_path()
    )
    .is_err());
    fs::write(root.path().join("local_mod.lua"), "return {value=42}").unwrap();
    fs::write(
        root.path().join(entry),
        r#"
        assert(not io and not os and not ffi and not debug and not jit and not package)
        assert(not load and not loadfile and not dofile and not loadstring)
        assert(not pcall(require, "../outside"))
        assert(not pcall(require, "ffi"))
        assert(require("local_mod").value == 42)
        return {activate=function() end}
    "#,
    )
    .unwrap();
    let guest = Guest::activate(root.path(), entry, "example", |_, _| unreachable!()).unwrap();
    assert!(guest.invoke("unregistered", &json!({})).is_err());
}

#[test]
fn validation_never_runs_code_and_execution_has_an_instruction_budget() {
    let root = tempfile::tempdir().unwrap();
    let entry = Path::new("main.lua");
    fs::write(
        root.path().join(entry),
        "local a=0; for i=1,50000000 do a=a+i end; return {activate=function() end}",
    )
    .unwrap();
    Guest::validate(root.path(), entry).unwrap();
    let result = Guest::activate(root.path(), entry, "example", |_, _| unreachable!());
    assert!(result
        .err()
        .unwrap()
        .to_string()
        .contains("instruction limit"));
}

#[test]
fn recursive_table_cannot_expand_unbounded_json() {
    let lua = environment(MEMORY).unwrap();
    let table: LuaValue = lua.load("local t={}; t.child=t; return t").eval().unwrap();
    assert!(to_json(table, 0, &mut 8192).is_err());
}
