use pet_ipc::Queue;

#[test]
fn temporary_mapping_is_exclusive_and_survives_until_last_reader() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("临时 角色.shm");
    let mut writer = Queue::create_temporary(&path, 8, 128).unwrap();
    let mut reader = Queue::attach(&path, false).unwrap();
    assert!(Queue::create_temporary(&path, 8, 128).is_err());
    writer.publish("世界").unwrap();
    drop(writer);
    assert_eq!(reader.read().unwrap(), ["世界"]);
    drop(reader);
    assert!(!path.exists());
    std::fs::write(&path, b"existing data").unwrap();
    assert!(Queue::create_temporary(&path, 8, 128).is_err());
    assert_eq!(std::fs::read(&path).unwrap(), b"existing data");
}

#[cfg(windows)]
#[test]
fn windows_closes_abandoned_generation_without_drop() {
    use std::{env, process::Command};
    const KEY: &str = "BANDORI_TEST_TEMPORARY_QUEUE_PATH";
    if let Some(path) = env::var_os(KEY) {
        let path = std::path::Path::new(&path);
        let mut writer = Queue::create_temporary(path, 8, 128).unwrap();
        let mut reader = Queue::attach(path, false).unwrap();
        writer.publish("ACK").unwrap();
        assert_eq!(reader.read().unwrap(), ["ACK"]);
        std::process::exit(42);
    }
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("crash.shm");
    let status = Command::new(env::current_exe().unwrap())
        .args([
            "--exact",
            "windows_closes_abandoned_generation_without_drop",
        ])
        .env(KEY, &path)
        .status()
        .unwrap();
    assert_eq!(status.code(), Some(42));
    assert!(!path.exists());
}

#[test]
fn nonblocking_publish_preserves_the_pending_slot_after_contention() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("writer.shm");
    let mut queue = Queue::create_temporary(&path, 2, 128).unwrap();
    let mut reader = Queue::attach(&path, false).unwrap();
    let lock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&path)
        .unwrap();
    fs2::FileExt::lock_exclusive(&lock).unwrap();
    assert!(matches!(
        queue.try_publish("pending"),
        Err(pet_ipc::Error::InUse)
    ));
    fs2::FileExt::unlock(&lock).unwrap();
    queue.try_publish("pending").unwrap();
    assert_eq!(reader.read().unwrap(), ["pending"]);
    assert_eq!(reader.dropped_messages(), 0);
}
