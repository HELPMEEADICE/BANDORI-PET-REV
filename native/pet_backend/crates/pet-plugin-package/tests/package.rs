use pet_plugin_package::*;
use serde_json::{json, Value};
use std::{
    fs,
    io::{Cursor, Write},
    path::Path,
};
use tempfile::tempdir;
use zip::{write::SimpleFileOptions, ZipWriter};

fn fixture(language: &str, execution: &str) -> Value {
    let ext = match language {
        "python" => "py",
        "lua" => "lua",
        _ => "wasm",
    };
    let target = if execution == "native" {
        "main"
    } else {
        "worker"
    };
    json!({"schema_version":1,"id":"demo.plugin","name":"Example","language":language,
      "execution":execution,"api":">=1.0","app":">=3","version":"1.0","permissions":{"events":true},
      "entrypoints":{target:format!("main.{ext}")}})
}

fn write_plugin(root: &Path, value: &Value) {
    fs::create_dir_all(root).unwrap();
    fs::write(root.join("plugin.json"), value.to_string()).unwrap();
    fs::write(root.join("main.py"), b"raise RuntimeError('must not run')").unwrap();
}

#[test]
fn discovery_is_sorted_and_non_executing() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    let inspect = || discover(root, "3.3", "windows", "x64").unwrap();
    assert!(inspect().is_empty());
    let mut m = fixture("python", "managed");
    for name in ["b", "a"] {
        write_plugin(&root.join(name), &m);
    }
    m["api"] = json!(">=2");
    write_plugin(&root.join("c"), &m);
    write_plugin(&root.join("d"), &json!({}));
    let rows = inspect();
    assert_eq!(rows.len(), 4);
    assert_eq!(rows[0]["manifest"]["id"], "demo.plugin");
    assert_eq!(rows[0]["scan"]["sources"], json!(["main.py"]));
    assert_eq!(rows[1]["error"], "Duplicate plugin id");
    assert!(rows[2]["error"].as_str().unwrap().contains("plugin API"));
    assert!(rows[3]["error"].is_string());
}

#[test]
fn lua_reflection_binary_and_sensitive_findings() {
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    let manifest = fixture("lua", "managed");
    fs::write(
        root.join("main.lua"),
        "require 'ffi'\npassword = 'long_secret_sample'",
    )
    .unwrap();
    fs::write(root.join("binary.txt"), b"MZ\x01").unwrap();
    let result = scan(root, &manifest, false).unwrap();
    let report = report(
        &manifest,
        result["findings"].as_array().unwrap().clone(),
        json!({}),
        "",
    );
    assert_eq!(report["blocked"], true);
    assert_eq!(report["risk"], "critical");
    let output = report.to_string();
    for code in [
        "NATIVE_BINARY_MAGIC",
        "LUA_FFI",
        "HARDCODED_SECRET",
        "UNDECLARED_PERMISSION",
    ] {
        assert!(output.contains(code));
    }
    assert!(!output.contains("long_secret_sample"));
}

fn archive(extra: &str) -> Vec<u8> {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    let manifest = fixture("python", "managed").to_string();
    for (name, content) in [
        ("plugin.json", manifest.as_bytes()),
        ("main.py", b"pass"),
        (extra, b"extra"),
    ] {
        zip.start_file(name, SimpleFileOptions::default()).unwrap();
        zip.write_all(content).unwrap();
    }
    zip.finish().unwrap().into_inner()
}

#[test]
fn rejects_broken_or_ambiguous_zips_and_cleans_staging() {
    let temp = tempdir().unwrap();
    let source = temp.path().join("plugin.zip");
    let out = temp.path().join("payload");
    let run = || stage(&source, &out, &[], "3.3", "windows", "x64");
    let mut duplicate = archive("also.py");
    for i in 0..duplicate.len() - 7 {
        if &duplicate[i..i + 7] == b"also.py" {
            duplicate[i..i + 7].copy_from_slice(b"main.py");
        }
    }
    let mut local_mismatch = archive("extra.py");
    local_mismatch[30] = b'X';
    for bytes in [
        local_mismatch,
        vec![0; 10],
        archive("../outside"),
        archive("MAIN.PY"),
        duplicate,
    ] {
        fs::write(&source, &bytes).unwrap();
        assert!(run().is_err());
        assert!(!out.exists());
    }
    let input = archive("readme.txt");
    fs::write(&source, &input).unwrap();
    let result = run().unwrap();
    assert_eq!(result["package_sha256"], fingerprint(&input));
    assert_eq!(fs::read(out.join("main.py")).unwrap(), b"pass");
}

#[test]
fn install_undo_uninstall_and_data_retention() {
    for (language, execution) in [
        ("python", "managed"),
        ("python", "native"),
        ("wasm", "managed"),
    ] {
        let temp = tempdir().unwrap();
        let packages = temp.path().join("packages");
        let staging = temp.path().join("staging");
        let data = temp.path().join("data");
        let source = temp.path().join("source");
        let payload = staging.join("test/payload");
        let saved = data.join("demo.plugin/settings.json");
        fs::create_dir_all(payload.parent().unwrap()).unwrap();
        fs::create_dir_all(saved.parent().unwrap()).unwrap();
        fs::write(&saved, b"{}").unwrap();
        fs::create_dir(&packages).unwrap();
        write_plugin(&source, &fixture(language, execution));
        if language == "wasm" {
            fs::write(source.join("main.wasm"), b"\0asm\x01\0\0\0").unwrap();
        }
        let preview = stage(&source, &payload, &[], "3.3", "windows", "x64").unwrap();
        let seal = preview["payload_sha256"].as_str().unwrap();
        let install =
            || Transaction::install(&staging, &packages, &payload, seal, "demo.plugin", "1.0");
        let installed = packages.join("demo.plugin/1.0");
        let tmp = payload.join("tamper");
        fs::write(&tmp, b"x").unwrap();
        assert!(install().is_err());
        fs::remove_file(&tmp).unwrap();
        drop(install().unwrap()); // simulate failure publishing state
        assert!(payload.is_dir());
        assert!(!installed.exists());
        install().unwrap().commit();
        assert!(installed.join("plugin.json").exists());
        assert!(!payload.exists());
        drop(Transaction::uninstall(&packages, &data, "demo.plugin", true).unwrap());
        assert!(installed.is_dir());
        assert!(saved.is_file());
        Transaction::uninstall(&packages, &data, "demo.plugin", false)
            .unwrap()
            .commit();
        assert!(saved.is_file());
        assert!(!installed.exists());
    }
}

#[test]
fn updates_preserve_per_version_grants() {
    let mut preview = json!({"manifest":fixture("python","managed"),"report":{"blocked":false}});
    let install = |item, p: &Value| install_record(item, p, Path::new("demo"), None, false);
    let mut first = install(json!({}), &preview).unwrap();
    first["granted_permissions"] = json!({});
    preview["manifest"]["version"] = json!("1.10");
    let second = install(first, &preview).unwrap();
    preview["manifest"]["version"] = json!("1.9");
    assert!(install(second.clone(), &preview).is_err());
    let restored = rollback(second).unwrap();
    assert_eq!(restored["active_version"], "1.0");
    assert_eq!(restored["granted_permissions"], json!({}));
    assert_eq!(restored["previous_version"], "1.10");
    assert_eq!(
        list_installed(&json!({"demo.plugin":restored}))[0]["active"]["manifest"]["version"],
        "1.0"
    );
}

#[test]
fn descriptor_requires_matching_id_and_full_hash() {
    let mut v = json!({"id":"demo.plugin","version":"1.10","sha256":"AA".repeat(32),"package_url":"https://example.org/demo"});
    let check = |id, v: &Value| update_descriptor(v.to_string().as_bytes(), id, "1.9");
    assert_eq!(check("demo.plugin", &v).unwrap()["update_available"], true);
    assert!(check("different", &v).is_err());
    v["sha256"] = json!("00");
    assert!(check("demo.plugin", &v).is_err());
}

#[cfg(windows)]
#[test]
fn locked_source_never_publishes_partial_contents() {
    use std::os::windows::fs::OpenOptionsExt;
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    let src = root.join("src");
    write_plugin(&src, &fixture("python", "managed"));
    let _lock = fs::OpenOptions::new()
        .read(true)
        .share_mode(0)
        .open(src.join("main.py"))
        .unwrap();
    let out = root.join("payload");
    assert!(stage(&src, &out, &[], "3.3", "windows", "x64").is_err());
    assert!(!out.exists());
}

#[cfg(unix)]
#[test]
fn linked_file_is_never_staged() {
    let tmp = tempdir().unwrap();
    let src = tmp.path().join("src");
    write_plugin(&src, &fixture("python", "managed"));
    std::os::unix::fs::symlink(src.join("main.py"), src.join("second.py")).unwrap();
    assert!(stage(
        &src,
        &tmp.path().join("payload"),
        &[],
        "3.3",
        "linux",
        "x64"
    )
    .is_err());
}

#[test]
fn batch_discovery_keeps_first_id_in_path_order() {
    let tmp = tempdir().unwrap();
    for i in (0..40).rev() {
        let mut m = fixture("python", "managed");
        m["id"] = json!(format!("plugin.{}", i % 20));
        write_plugin(&tmp.path().join(format!("{i:02}")), &m);
    }
    let rows = discover(tmp.path(), "3.3", "windows", "x64").unwrap();
    assert_eq!(rows.len(), 40);
    for (i, row) in rows.iter().enumerate() {
        if i < 20 {
            assert_eq!(row["manifest"]["id"], format!("plugin.{i}"));
        } else {
            assert_eq!(row["error"], "Duplicate plugin id");
        }
    }
}

#[test]
fn persistence_failure_restores_preview_and_leaves_active_version_untouched() {
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    let state = root.join("plugins.json");
    let staging = root.join("staging");
    let packages = root.join("packages");
    let source = root.join("source");
    let staged = staging.join("preview");
    let payload = staged.join("payload");
    let active = packages.join("demo.plugin/0.9");
    fs::create_dir_all(&active).unwrap();
    fs::create_dir_all(&staged).unwrap();
    fs::write(active.join("main.py"), b"previous").unwrap();
    let before = json!({"plugins":{"demo.plugin":{"active_version":"0.9","versions":{"0.9":{}}}}})
        .to_string();
    fs::write(&state, &before).unwrap();
    write_plugin(&source, &fixture("python", "managed"));
    let item = stage(&source, &payload, &[], "3.3", "windows", "x64").unwrap();
    let store = Store {
        state: &state,
        packages: &packages,
    };
    let mut preview =
        json!({"manifest":item["manifest"],"staging_path":staged,"report":{"blocked":true}});
    let blocked = store
        .install(&staging, preview.clone(), "invalid", None, false, false)
        .unwrap_err();
    assert!(blocked.to_string().contains("blocking"));
    preview["report"]["blocked"] = json!(false);
    // A record beyond the state's nesting budget fails at save, after directory publication.
    let mut deep = Value::Null;
    for _ in 0..128 {
        deep = Value::Array(vec![deep]);
    }
    preview["report"]["detail"] = deep;
    let err = store
        .install(
            &staging,
            preview,
            item["payload_sha256"].as_str().unwrap(),
            None,
            false,
            false,
        )
        .unwrap_err();
    assert!(err.to_string().contains("nesting limit"), "{err}");
    assert_eq!(fs::read_to_string(&state).unwrap(), before);
    assert_eq!(fs::read(active.join("main.py")).unwrap(), b"previous");
    assert!(payload.join("main.py").is_file());
    assert!(!packages.join("demo.plugin/1.0").exists());
    assert_eq!(fs::read_dir(packages).unwrap().count(), 1);
}
