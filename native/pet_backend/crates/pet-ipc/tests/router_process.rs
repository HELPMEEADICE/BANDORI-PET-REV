//! The parent owns a Router. Only independently spawned native processes read
//! or write the rings. No Python interpreter, Qt loop or callback is involved.
use pet_ipc::{message, router::Router, Envelope, Queue};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::thread;
use std::time::{Duration, Instant};

const ROOT: &str = "BANDORI_IPC_TEST_ROOT";
const ROLE: &str = "BANDORI_IPC_TEST_ROLE";
const HISTORY: &str = "SCREEN_HISTORY\t{\"user_key\":\"u\",\"character\":\"雪\",\"conv_id\":5}";
const READY: &str = "NATIVE_CONTROL\t{\"command\":\"status\",\"character\":\"雪\"}";
const OPEN: &str = "LIP\t雪\t0.750\t-0.100";
const RESET: &str = "LIP\t雪\t0.000\t0.000";
const BATCH: usize = 8;
const ROUNDS: usize = 64;

fn paths(dir: &Path) -> [PathBuf; 4] {
    ["in", "reliable", "out", "control"].map(|name| dir.join(name))
}

fn start(dir: &Path, topics: &[&str]) -> Router {
    Router::start(
        paths(dir),
        "router".into(),
        topics.iter().map(|s| (*s).into()).collect(),
        [32; 4],
    )
    .unwrap()
}

fn until(mut predicate: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(25);
    while !predicate() {
        assert!(Instant::now() < deadline, "native IPC timeout");
        thread::sleep(Duration::from_millis(1));
    }
}

// A failed assertion in the parent must not orphan a blocked peer in CI.
struct Peer(Child);

fn spawn(dir: &Path, role: &str) -> Peer {
    Peer(
        Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "rust_endpoints_route_without_an_event_consumer",
                "--nocapture",
            ])
            .env(ROOT, dir)
            .env(ROLE, role)
            .spawn()
            .unwrap(),
    )
}

impl Peer {
    fn join(mut self) {
        until(|| self.0.try_wait().unwrap().is_some());
        assert!(self.0.wait().unwrap().success());
    }
}

impl Drop for Peer {
    fn drop(&mut self) {
        if self.0.try_wait().ok().flatten().is_none() {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

fn send(q: &mut Queue, id: &str, line: &str) {
    let raw = message::encode(id, line, "", "", message::is_reliable(line));
    q.publish(&raw).unwrap();
}

fn next(q: &mut Queue) -> Envelope {
    let mut line = None;
    until(|| {
        line = q.read_available(Some(1)).unwrap().pop();
        line.is_some()
    });
    assert_eq!(q.dropped_messages(), 0);
    let frame: Envelope = serde_json::from_str(&line.unwrap()).unwrap();
    assert_eq!(frame.sender, "router");
    assert_eq!(frame.reliable, message::is_reliable(&frame.line));
    frame
}

fn expect(q: &mut Queue, line: &str, exclude: &str) {
    let frame = next(q);
    assert_eq!(
        (frame.line.as_str(), frame.exclude.as_str()),
        (line, exclude)
    );
}

fn position(id: &str, x: i32) -> String {
    format!(
        "PEER_POS\t{}",
        json!({
            "character":"雪", "instance":id, "x":x, "y":-123, "w":300, "h":400,
            "output_origin":[-1920,0], "scale":1.25
        })
    )
}

fn command(index: usize, n: usize) -> String {
    format!(
        "NATIVE_CONTROL\t{}",
        json!({
            "character":format!("role{index}"), "command":"status", "request":n
        })
    )
}

fn actor(dir: &Path, role: &str) {
    // The receiver can start late but must observe every control frame.
    let [mut input, mut reliable, mut output, mut control] =
        paths(dir).map(|p| Queue::attach(&p, role == "restart").unwrap());
    match role {
        "send" | "crash" | "restart" => {
            send(&mut reliable, "pet-a", "REGISTER\tPET\t雪");
            if role == "send" {
                send(&mut reliable, "pet-b", "REGISTER\tPET\t雪");
            }
            send(&mut reliable, "chat-a", "REGISTER\tCHAT\t雪");
            send(&mut reliable, "chat-a", READY);
            // Acknowledge registration on the control ring before racing
            // transient writes on the independent input ring.
            expect(&mut control, READY, "");
            send(&mut input, "chat-a", OPEN);
            send(&mut input, "pet-a", &position("pet-a", -10));
            if role == "crash" {
                thread::sleep(Duration::from_secs(30));
                panic!("expected the parent to kill this process");
            }
            if role == "restart" {
                return;
            }
            send(&mut input, "pet-b", &position("pet-b", 77));
            send(&mut input, "chat-a", "ACTION\t雪\twave");
            send(&mut input, "chat-a", "EMOTION\t雪\tjoy");
            send(&mut reliable, "chat-a", HISTORY);
            send(&mut reliable, "chat-a", "POKE_USER\t{}");
            send(&mut input, "pet-b", &position("pet-a", 999));
            send(&mut input, "chat-a", "LIP\t雪\tNaN");
            send(&mut reliable, "pet-b", HISTORY);
            send(&mut reliable, "chat-a", "SHUTDOWN");
        }
        "receive" | "watch" => {
            expect(&mut control, READY, "");
            expect(&mut output, OPEN, "");
            expect(&mut output, &position("pet-a", -10), "pet-a");
            if role == "watch" {
                expect(&mut output, RESET, "");
                let offline = next(&mut control);
                assert_eq!(offline.exclude, "pet-a");
                assert_eq!(offline.line, "PEER_OFFLINE\t{\"character\":\"雪\"}");
                return;
            }
            expect(&mut output, &position("pet-b", 77), "pet-b");
            expect(&mut output, "ACTION\t雪\twave", "");
            expect(&mut output, "EMOTION\t雪\tjoy", "");
            expect(&mut control, HISTORY, "chat-a");
            expect(&mut control, "POKE_USER\t{}", "");
        }
        "writer0" | "writer1" => {
            let i = usize::from(role == "writer1");
            let id = format!("chat-{i}");
            send(&mut reliable, &id, &format!("REGISTER\tCHAT\trole{i}"));
            send(
                &mut reliable,
                &id,
                &format!("CHAT_EVENT\t{{\"writer\":{i}}}"),
            );
            for round in 0..ROUNDS {
                while next(&mut control).line != "FOCUS_SETTINGS" {}
                for offset in 0..BATCH {
                    send(&mut input, &id, &format!("LIP\trole{i}\t0.{offset}\t0.5"));
                    send(&mut reliable, &id, &command(i, round * BATCH + offset));
                }
            }
        }
        "reader" => {
            for _ in 0..2 {
                assert!(next(&mut control).line.starts_with("CHAT_EVENT\t"));
            }
            let mut counts = [0; 2];
            for _ in 0..ROUNDS {
                // Test-only credit via an ordinary excluded broadcast. Bound
                // outstanding data below the v1 ring capacity; no hidden ACK
                // guarantee is assumed for a paused native control reader.
                send(&mut reliable, "observer", "FOCUS_SETTINGS");
                expect(&mut control, "FOCUS_SETTINGS", "observer");
                for _ in 0..(2 * BATCH) {
                    let frame = next(&mut control);
                    let data: Value =
                        serde_json::from_str(frame.line.split_once('\t').unwrap().1).unwrap();
                    let i = usize::from(data["character"] == "role1");
                    assert_eq!(frame.line, command(i, counts[i]));
                    counts[i] += 1;
                }
            }
            assert_eq!(counts, [BATCH * ROUNDS; 2]);
        }
        other => panic!("unknown child role: {other}"),
    }
}

#[test]
fn rust_endpoints_route_without_an_event_consumer() {
    if let Some(dir) = std::env::var_os(ROOT) {
        return actor(Path::new(&dir), &std::env::var(ROLE).unwrap());
    }
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let router = start(dir, &[]);
    let receiver = spawn(dir, "receive");
    spawn(dir, "send").join();
    receiver.join();
    router.sync().unwrap();
    for (id, x) in [("pet-a", -10), ("pet-b", 77)] {
        assert_eq!(
            router.position(id).unwrap().unwrap(),
            position(id, x).split_once('\t').unwrap().1
        );
    }
    let stats = router.stats().unwrap();
    assert_eq!(stats.events, 0);
    assert!(router.drain().unwrap().is_empty());
    assert_eq!(stats.forwarded, 8);
    assert_eq!(stats.rejected, 4);
    assert_eq!(stats.coalesced + stats.publish_errors, 0);
}

#[test]
fn concurrent_controls_are_ordered_while_the_business_mailbox_is_paused() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let router = start(dir, &["CHAT_EVENT"]);
    let reader = spawn(dir, "reader");
    let first = spawn(dir, "writer0");
    let second = spawn(dir, "writer1");
    reader.join();
    first.join();
    second.join();
    router.sync().unwrap();
    let mut events = router.drain().unwrap();
    events.sort();
    assert_eq!(
        events,
        [
            ("chat-0".into(), "CHAT_EVENT\t{\"writer\":0}".into()),
            ("chat-1".into(), "CHAT_EVENT\t{\"writer\":1}".into()),
        ]
    );
    let stats = router.stats().unwrap();
    assert_eq!(stats.events, 2);
    assert_eq!(stats.dropped_reliable + stats.dropped_transient, 0);
    assert_eq!(
        stats.publish_errors + stats.rejected + stats.event_overflow,
        0
    );
    assert_eq!(stats.received, (4 + ROUNDS * (4 * BATCH + 1)) as u64);
    assert_eq!(stats.forwarded + stats.coalesced, stats.received - 2);
}

#[test]
fn killed_peers_expire_reset_and_reconnect_without_leaving_locks() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let router = start(dir, &["UNREGISTER", "PEER_OFFLINE"]);
    let watch = spawn(dir, "watch");
    let mut victim = spawn(dir, "crash");
    until(|| router.position("pet-a").unwrap().is_some());
    victim.0.kill().unwrap();
    assert!(!victim.0.wait().unwrap().success());
    watch.join();
    assert!(router.peers().unwrap().is_empty());
    let mut events = router.drain().unwrap();
    events.sort();
    assert_eq!(
        events,
        [
            ("chat-a".into(), "UNREGISTER\tCHAT\t雪".into()),
            (
                "pet-a".into(),
                "PEER_OFFLINE\t{\"character\":\"雪\"}".into()
            ),
            ("pet-a".into(), "UNREGISTER\tPET\t雪".into()),
        ]
    );
    spawn(dir, "restart").join();
    router.sync().unwrap();
    assert!(router.position("pet-a").unwrap().is_some());
    router.close();
    router.close();
    for path in paths(dir) {
        assert!(!path.exists());
        assert!(!path.with_extension("wake").exists());
    }
    let fresh = start(dir, &[]);
    assert!(fresh.peers().unwrap().is_empty());
    fresh.close();
}
