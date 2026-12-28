//! Time the Rust-only portion of package management. No Python syntax or WASM validation.
use ed25519_dalek::{Signer, SigningKey};
use pet_plugin_core::Manifest;
use pet_plugin_package::{discover, report, scan, signed_document, stage, verify_archive, Store};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    hint::black_box,
    io::{Cursor, Write},
    path::Path,
    time::Instant,
};
use tempfile::tempdir;
use zip::{write::SimpleFileOptions, CompressionMethod, ZipWriter};

fn archive(files: BTreeMap<String, Vec<u8>>, signed: bool) -> Vec<u8> {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    let mut all = files;
    if signed {
        let key = SigningKey::from_bytes(&[0; 32]); // deterministic, disposable test fixture
        let document = signed_document(all.clone(), "Example Publisher").unwrap();
        all.insert(
            "META-INF/public_key.ed25519".into(),
            key.verifying_key().to_bytes().to_vec(),
        );
        all.insert(
            "META-INF/signature.ed25519".into(),
            key.sign(&document).to_bytes().to_vec(),
        );
        all.insert("META-INF/files.json".into(), document);
    }
    for (name, data) in all {
        zip.start_file(
            name,
            SimpleFileOptions::default().compression_method(CompressionMethod::Stored),
        )
        .unwrap();
        zip.write_all(&data).unwrap();
    }
    zip.finish().unwrap().into_inner()
}

fn median_us(count: usize, mut action: impl FnMut() -> f64) -> f64 {
    action();
    let mut values: Vec<_> = (0..count).map(|_| action()).collect();
    values.sort_by(f64::total_cmp);
    (values[count / 2] * 1e9).round() / 1000.
}

fn main() {
    let sample =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../examples/plugins/python_managed");
    let manifest = fs::read(sample.join("plugin.json")).unwrap();
    let main = fs::read(sample.join("main.py")).unwrap();
    let files = BTreeMap::from([
        ("plugin.json".to_owned(), manifest.clone()),
        ("main.py".to_owned(), main.clone()),
    ]);
    let signed = archive(files.clone(), true);
    let package = archive(files, false);
    let mut results = json!({"os":std::env::consts::OS,"arch":std::env::consts::ARCH,"unit":"median_us","profile":"release","sample":"examples/plugins/python_managed","stored_bytes":package.len(),"signed_bytes":signed.len()});
    let tmp = tempdir().unwrap();
    let source = tmp.path().join("test.zip");
    fs::write(&source, &package).unwrap();
    results["manifest_101"] = json!(median_us(101, || {
        let start = Instant::now();
        black_box(
            Manifest::from_bytes(
                &manifest,
                "3.3.0",
                std::env::consts::OS,
                std::env::consts::ARCH,
            )
            .unwrap(),
        );
        start.elapsed().as_secs_f64()
    }));
    results["verify_101"] = json!(median_us(101, || {
        let start = Instant::now();
        let signature = verify_archive(&signed, &[]);
        let elapsed = start.elapsed().as_secs_f64();
        assert_eq!(signature["status"], "valid_untrusted");
        elapsed
    }));
    for count in [10, 100, 1000] {
        let dir = tempdir().unwrap();
        let mut m: Value = serde_json::from_slice(&manifest).unwrap();
        for i in 0..count {
            let path = dir.path().join(i.to_string());
            fs::create_dir(&path).unwrap();
            m["id"] = json!(format!("bench.plugin.{i}"));
            fs::write(path.join("plugin.json"), m.to_string()).unwrap();
            fs::write(path.join("main.py"), &main).unwrap();
        }
        results["discover_5"][count.to_string()] = json!(median_us(5, || {
            let start = Instant::now();
            let rows = discover(
                dir.path(),
                "3.3.0",
                std::env::consts::OS,
                std::env::consts::ARCH,
            )
            .unwrap();
            let elapsed = start.elapsed().as_secs_f64();
            assert_eq!(rows.len(), count);
            assert!(rows.iter().all(|v| v["manifest"].is_object()));
            elapsed
        }));
    }
    for install in [false, true] {
        results[if install {
            "stage_scan_install_21"
        } else {
            "stage_scan_21"
        }] = json!(median_us(21, || {
            let dir = tempdir().unwrap();
            let staging = dir.path().join("staging");
            let stage_path = staging.join("one");
            let payload = stage_path.join("payload");
            let packages = dir.path().join("packages");
            fs::create_dir_all(&stage_path).unwrap();
            fs::create_dir(&packages).unwrap();
            let start = Instant::now();
            let staged = stage(
                &source,
                &payload,
                &[],
                "3.3.0",
                std::env::consts::OS,
                std::env::consts::ARCH,
            )
            .unwrap();
            let m = &staged["manifest"];
            let inspected = scan(&payload, m, false).unwrap();
            let report = report(
                m,
                inspected["findings"].as_array().unwrap().clone(),
                staged["signature"].clone(),
                staged["package_sha256"].as_str().unwrap(),
            );
            assert_eq!(report["blocked"], false);
            if install {
                let preview =
                    json!({"manifest":m,"source":source,"staging_path":stage_path,"report":report});
                Store {
                    state: &dir.path().join("plugins.json"),
                    packages: &packages,
                }
                .install(
                    &staging,
                    preview,
                    staged["payload_sha256"].as_str().unwrap(),
                    None,
                    false,
                    false,
                )
                .unwrap();
            }
            start.elapsed().as_secs_f64()
        }));
    }
    println!("{}", serde_json::to_string_pretty(&results).unwrap());
}
