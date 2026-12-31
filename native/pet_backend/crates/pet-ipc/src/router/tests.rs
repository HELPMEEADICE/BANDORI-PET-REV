use super::*;
use crate::{message::encode, Envelope};
use serde_json::json;
use std::error::Error;

type Test = std::result::Result<(), Box<dyn Error>>;

fn fixture(topics: &[&str]) -> (tempfile::TempDir, Router, [Queue; 4]) {
    let dir = tempfile::tempdir().unwrap();
    let paths = ["in", "reliable", "out", "control"].map(|n| dir.path().join(n));
    let r = Router::start(
        paths.clone(),
        "owner".into(),
        topics.iter().map(|s| s.to_string()).collect(),
        [32; 4],
    )
    .unwrap();
    let queues = paths.map(|p| Queue::attach(&p, true).unwrap());
    (dir, r, queues)
}

fn read(q: &mut Queue) -> Vec<(String, String)> {
    q.read()
        .unwrap()
        .iter()
        .map(|raw| {
            let e: Envelope = serde_json::from_str(raw).unwrap();
            assert_eq!(e.sender, "owner");
            assert_eq!(e.reliable, is_reliable(&e.line));
            (e.exclude, e.line)
        })
        .collect()
}

#[test]
fn first_position_follows_registration_without_waiting_for_transient_input() -> Test {
    let (dir, r, [mut input, mut reliable, mut out, _]) = fixture(&["POSITION_READY"]);
    r.own_pet("a".into(), "anon".into(), "casual".into())?;
    let mut stalled = crate::MappedRegion::attach(&dir.path().join("in"))?;
    let lock = stalled.lock()?;
    let pos = |x: i32| {
        format!(
            "PEER_POS\t{}",
            json!({"character":"anon","instance":"a","x":x,"w":220,"h":400})
        )
    };
    reliable.publish(&encode("a", "REGISTER\tPET\tanon", "", "", true))?;
    reliable.publish(&encode("a", &pos(1), "", "", true))?;
    r.sync_settings()?;
    assert_eq!(r.drain()?, [("a".into(), pos(1))]);
    assert_eq!(read(&mut out), [("a".into(), pos(1))]);
    stalled.unlock(&lock)?;
    input.publish(&encode("a", &pos(2), "", "", false))?;
    r.sync()?;
    assert_eq!(r.position("a")?.as_deref(), Some(split(&pos(2)).1));
    assert!(r.drain()?.is_empty());
    assert_eq!(r.stats()?.rejected, 0);
    Ok(())
}

#[test]
fn two_instances_authority_and_last_offline() -> Test {
    let (_dir, r, [mut input, mut ctl, mut out, mut commands]) =
        fixture(&["PEER_OFFLINE", "POSITION_READY"]);
    for id in ["a", "b"] {
        ctl.publish(&encode(id, "REGISTER\tPET\t雪", "", "", true))?;
    }
    r.sync()?;
    assert!(r.has_pet()?);
    for i in 0..3 {
        for id in ["a", "b"] {
            let pos = format!(
                "PEER_POS\t{}",
                json!({"character":"雪","instance":id,"x":i,"w":220,"h":400,"wayland_scale":1.5})
            );
            input.publish(&encode(id, &pos, "", "", false))?;
            r.sync()?;
            assert_eq!(read(&mut out), [(id.to_owned(), pos.clone())]);
            assert_eq!(r.position(id)?.as_deref(), Some(split(&pos).1));
        }
    }
    assert_eq!(r.drain()?.len(), 2);
    input.publish(&encode(
        "a",
        "PEER_POS\t{\"character\":\"雪\",\"instance\":\"b\"}",
        "",
        "",
        false,
    ))?;
    input.publish(&encode(
        "x",
        "PEER_POS\t{\"character\":\"雪\"}",
        "",
        "",
        false,
    ))?;
    ctl.publish(&encode("x", "SHUTDOWN", "", "", true))?;
    r.sync()?;
    assert!(read(&mut out).is_empty() && read(&mut commands).is_empty());
    assert_eq!(r.stats()?.rejected, 3);
    ctl.publish(&encode("a", "UNREGISTER\t", "", "", true))?;
    r.sync()?;
    let events = read(&mut commands);
    assert_eq!(events.len(), 1);
    assert!(events[0].1.contains("\"instance\":\"a\""));
    assert!(r.position("a")?.is_none() && r.position("b")?.is_some());
    assert!(r.drain()?.is_empty());
    r.with(|s| s.expire(Instant::now() + TTL + Duration::from_secs(1)))?;
    assert!(!r.has_pet()?);
    assert_eq!(
        read(&mut commands),
        [("b".into(), "PEER_OFFLINE\t{\"character\":\"雪\"}".into())]
    );
    assert_eq!(r.drain()?.len(), 1);
    Ok(())
}

#[test]
fn reliable_history_settings_replay_and_late_shutdown() -> Test {
    let (_dir, r, [_, mut ctl, _, mut commands]) =
        fixture(&["SETTINGS", "CHAT_INTERACTION", "CONVERSATION_LEFT"]);
    let setting = "SETTINGS\t{\"fps\":90}";
    assert!(r.publish(setting, "source", true)?);
    assert!(r.publish("SCREEN_STATUS\t{}", "", true)?);
    assert_eq!(read(&mut commands).len(), 2);
    let msg = |line| encode("chat-1", line, "forged", "", false);
    let history = "SCREEN_HISTORY\t{\"character\":\"a\",\"user_key\":\"u\",\"conv_id\":7}";
    for line in [
        history,
        "REGISTER\tCHAT\ta",
        "REGISTER\tCHAT\ta",
        history,
        "SCREEN_HISTORY\t{\"character\":\"a\",\"user_key\":\"u\",\"conv_id\":true}",
        "CHAT_INTERACTION\t[false,\"u\",\"a\",7]",
        "CHAT_INTERACTION\t[false,\"u\",\"a\",7]",
        "CHAT_INTERACTION\t[true,\"u\",\"b\",8]",
        "SETTINGS\t{\"pending\":true}",
    ] {
        ctl.publish(&msg(line))?;
    }
    r.sync()?;
    assert_eq!(
        read(&mut commands),
        [
            ("".into(), setting.into()),
            ("chat-1".into(), history.into())
        ]
    );
    assert!(r.chat_busy()?);
    let events = r.drain()?;
    assert_eq!(events.len(), 4);
    assert_eq!(events[1].1, "CONVERSATION_LEFT\t[\"u\",\"a\",7]");
    assert_eq!(events[3].1, "SETTINGS\t{\"pending\":true}");
    r.publish("SHUTDOWN", "", false)?;
    for _ in 0..3 {
        ctl.publish(&msg("REGISTER\tCHAT\ta"))?;
    }
    r.sync()?;
    assert_eq!(
        read(&mut commands),
        vec![(String::new(), "SHUTDOWN".to_string()); 2]
    );
    assert_eq!(r.stats()?.shutdown_replies, 1);
    Ok(())
}

#[test]
fn newest_pose_and_owned_double_click_are_native() -> Test {
    let (_dir, r, [_, _, mut out, mut commands]) =
        fixture(&["POKE_USER", "NATIVE_EVENT", "UNREGISTER"]);
    let msg = |line| encode("chat-1", line, "", "", false);
    let pet = |line| encode("pet", line, "", "", true);
    let click="NATIVE_EVENT\t{\"character\":\"c\",\"costume\":\"d\",\"event\":\"double_click\",\"data\":{}}";
    let now = Instant::now();
    r.with(|s| {
        s.route_batch(
            vec![
                msg("REGISTER\tCHAT\tc"),
                pet("REGISTER\tPET\tc"),
                pet(click),
            ],
            now,
            false,
        );
        s.route_batch(
            vec![
                msg("LIP\tc\t0.10"),
                msg("ACTION\tc\tjump"),
                msg("LIP\tc\t0.85"),
            ],
            now,
            true,
        );
    })?;
    assert!(read(&mut commands).is_empty());
    assert_eq!(
        read(&mut out),
        [
            ("".into(), "ACTION\tc\tjump".into()),
            ("".into(), "LIP\tc\t0.85".into())
        ]
    );
    r.own_pet("pet".into(), "c".into(), "d".into())?;
    r.with(|s| s.route_batch(vec![msg("UNREGISTER\t"), pet(click)], now, false))?;
    assert_eq!(read(&mut out), [("".into(), "LIP\tc\t0.000\t0.000".into())]);
    assert_eq!(read(&mut commands).len(), 1);
    let business = r.drain()?;
    assert_eq!(business.len(), 2);
    assert!(business[1].1.starts_with("POKE_USER\t"));
    assert_eq!(r.stats()?.coalesced, 1);
    Ok(())
}

#[test]
fn close_unblocks_waiter_and_releases_all_owners() -> Test {
    let (dir, router, queues) = fixture(&[]);
    drop(queues);
    std::thread::scope(|s| {
        let waiter = s.spawn(|| router.wait_ready());
        router.close();
        assert!(!waiter.join().unwrap());
    });
    router.close();
    for name in ["in", "reliable", "out", "control"] {
        assert!(!dir.path().join(name).exists());
        assert!(!dir.path().join(format!("{name}.wake")).exists());
        Queue::create(&dir.path().join(name), 4, 512)?;
    }
    Ok(())
}

#[test]
fn held_transactions_do_not_stall_other_lanes_or_shutdown() -> Test {
    let (dir, router, [mut input, mut reliable, mut output, mut control]) = fixture(&[]);
    let mut locked = crate::MappedRegion::attach(&dir.path().join("in"))?;
    let bytes = locked.lock()?;
    reliable.publish(&encode("p", "FOCUS_SETTINGS", "", "", true))?;
    router.sync_settings()?;
    assert_eq!(read(&mut control), [("p".into(), "FOCUS_SETTINGS".into())]);
    locked.unlock(&bytes)?;
    let mut blocked = crate::MappedRegion::attach(&dir.path().join("control"))?;
    let bytes = blocked.lock()?;
    for i in 0..8 {
        reliable.publish(&encode("p", &format!("CHAT_EVENT\t{i}"), "", "", true))?;
    }
    router.sync_settings()?;
    input.publish(&encode("p", "ACTION\tjump", "", "", false))?;
    let start = Instant::now();
    while output.cursor() == 0 {
        if let Some(frame) = read(&mut output).first() {
            assert_eq!(frame.1, "ACTION\tjump");
        }
        assert!(start.elapsed() < Duration::from_secs(2));
        std::thread::sleep(Duration::from_millis(1));
    }
    blocked.unlock(&bytes)?;
    router.sync()?;
    let got = read(&mut control);
    assert_eq!(got.len(), 8);
    for (i, (_, line)) in got.iter().enumerate() {
        assert_eq!(*line, format!("CHAT_EVENT\t{i}"));
    }
    assert_eq!(router.stats()?.publish_errors, 0);
    let bytes = locked.lock()?;
    router.sync_settings()?;
    router.close();
    locked.unlock(&bytes)?;
    Ok(())
}

#[test]
fn array_payloads_cannot_become_structs_or_reach_ui_handlers() -> Test {
    let (_dir, r, [mut input, mut reliable, mut output, _]) =
        fixture(&["NATIVE_EVENT", "PEER_POS"]);
    reliable.publish(&encode("p", "REGISTER\tPET\tc", "", "", true))?;
    reliable.publish(&encode(
        "p",
        "NATIVE_EVENT\t[\"c\",\"p\",null,null,null,\"ready\"]",
        "",
        "",
        true,
    ))?;
    input.publish("[\"p\",\"\",\"ACTION\\tjump\",\"\",false]")?;
    input.publish(&encode(
        "p",
        "PEER_POS\t[\"c\",\"p\",null,1,2,null]",
        "",
        "",
        false,
    ))?;
    r.sync()?;
    assert_eq!(r.stats()?.rejected, 3);
    assert!(r.drain()?.is_empty());
    assert!(read(&mut output).is_empty());
    Ok(())
}

#[test]
fn offline_discards_motion_queued_behind_a_stalled_consumer() -> Test {
    let (dir, r, [mut input, mut reliable, mut out, mut control]) = fixture(&[]);
    let mut locked = crate::MappedRegion::attach(&dir.path().join("out"))?;
    let bytes = locked.lock()?;
    reliable.publish(&encode("p", "REGISTER\tPET\tc", "", "", true))?;
    r.sync_settings()?;
    input.publish(&encode(
        "p",
        "PEER_POS\t{\"character\":\"c\",\"instance\":\"p\"}",
        "",
        "",
        false,
    ))?;
    let deadline = Instant::now() + Duration::from_secs(2);
    while r.position("p")?.is_none() {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(1));
    }
    reliable.publish(&encode("p", "UNREGISTER\t", "", "", true))?;
    r.sync_settings()?;
    assert_eq!(read(&mut control).len(), 1);
    locked.unlock(&bytes)?;
    r.sync()?;
    assert!(out.read()?.is_empty());
    assert!(r.position("p")?.is_none());
    assert_eq!(r.stats()?.coalesced, 1);
    Ok(())
}

#[test]
fn a_stalled_output_cannot_replay_obsolete_settings() -> Test {
    let (dir, router, [_, mut reliable, _, mut control]) = fixture(&[]);
    let old = "SETTINGS\t{\"language\":\"en\"}";
    let new = "SETTINGS\t{\"language\":\"zh\"}";
    assert!(router.publish(old, "", true)?);
    assert_eq!(read(&mut control), [("".into(), old.into())]);
    let mut stalled = crate::MappedRegion::attach(&dir.path().join("control"))?;
    let bytes = stalled.lock()?;
    assert!(router.publish(new, "settings", true)?);
    reliable.publish(&encode("p", "REGISTER\tPET\tc", "", "", true))?;
    router.sync_settings()?;
    stalled.unlock(&bytes)?;
    router.sync()?;
    assert_eq!(
        read(&mut control),
        [("settings".into(), new.into()), ("".into(), new.into())]
    );
    assert!(!router.publish(
        &format!("SETTINGS\t{}", "a".repeat(SLOT_BYTES as usize)),
        "",
        true
    )?);
    reliable.publish(&encode("other", "REGISTER\tPET\tc", "", "", true))?;
    router.sync()?;
    assert!(read(&mut control).is_empty());
    Ok(())
}

#[test]
fn a_full_mailbox_preserves_the_current_pose_and_wizard_completion() -> Test {
    let (_dir, r, [mut input, mut reliable, _, _]) = fixture(&["NATIVE_EVENT", "POSITION_READY"]);
    reliable.publish(&encode("p", "REGISTER\tPET\tc", "", "", true))?;
    for _ in 0..MAILBOX_SIZE / 16 {
        r.sync_settings()?;
        for _ in 0..16 {
            reliable.publish(&encode(
                "p",
                "NATIVE_EVENT\t{\"character\":\"c\"}",
                "",
                "",
                true,
            ))?;
        }
    }
    r.sync_settings()?;
    for x in 0..2 {
        let pos = format!(
            "PEER_POS\t{{\"character\":\"c\",\"instance\":\"p\",\"x\":{x},\"w\":2,\"h\":2}}"
        );
        input.publish(&encode("p", &pos, "", "", false))?;
        r.sync()?;
    }
    r.settings_exited("child".into())?;
    r.sync_settings()?;
    let events = r.drain()?;
    assert_eq!(events.len(), MAILBOX_SIZE + 2);
    assert!(events[MAILBOX_SIZE].1.contains("\"x\":1"));
    assert_eq!(
        events.last().unwrap(),
        &("child".into(), "SETTINGS_DRAINED".into())
    );
    assert_eq!(r.stats()?.event_overflow, 0);
    Ok(())
}

#[test]
fn presentation_heartbeats_only_wake_ui_on_change_or_resync() -> Test {
    let (_dir, r, [_, mut reliable, _, _]) = fixture(&["NATIVE_EVENT"]);
    r.own_pet("p".into(), "c".into(), "casual".into())?;
    let heartbeat = "REGISTER\tPET\tc".to_owned();
    let ready = "NATIVE_EVENT\t{\"character\":\"c\",\"event\":\"ready\"}".to_owned();
    let state = |visible: bool, pressed: bool| {
        format!(
            "NATIVE_EVENT\t{}",
            json!({
                "character":"c", "instance":"p", "costume":"casual", "event":"presentation",
                "data":{"visible":visible, "pressed":pressed}
            })
        )
    };
    let show = state(true, false);
    let pressed = state(true, true);
    let hidden = state(false, false);
    let mut deliver = |lines: &[&String]| -> Test {
        for line in lines {
            reliable.publish(&encode("p", line, "", "", true))?;
        }
        r.sync_settings()?;
        Ok(())
    };
    deliver(&[&heartbeat, &show])?;
    assert_eq!(r.drain()?, [("p".into(), show.clone())]);
    deliver(&[&heartbeat, &show, &heartbeat, &show])?;
    assert!(r.drain()?.is_empty());
    deliver(&[&pressed, &pressed, &show, &hidden, &hidden, &ready, &hidden])?;
    assert_eq!(
        r.drain()?.into_iter().map(|x| x.1).collect::<Vec<_>>(),
        [pressed, show, hidden.clone(), ready, hidden.clone()]
    );
    r.subscribe(vec![])?;
    deliver(&[&hidden])?;
    r.subscribe(vec!["NATIVE_EVENT".into()])?;
    deliver(&[&hidden])?;
    assert_eq!(r.drain()?, [("p".into(), hidden)]);
    Ok(())
}

#[test]
fn coalescing_preserves_order_and_rechecks_sender_after_unregister() -> Test {
    let (_dir, r, [_, _, mut out, _]) = fixture(&[]);
    let pet = |line: &str| encode("pet", line, "", "", false);
    let now = Instant::now();
    let pos = |x| format!("PEER_POS\t{{\"instance\":\"pet\",\"character\":\"c\",\"x\":{x}}}");
    r.with(|s| {
        s.route_batch(vec![pet("REGISTER\tPET\tc")], now, false);
        s.route_batch(
            vec![
                pet(&pos(1)),
                pet("ACTION\tc\tjump"),
                pet(&pos(2)),
                pet("PEER_POS\t{\"instance\":\"other\",\"character\":\"c\"}"),
                pet("LIP\tc\tNaN"),
                pet("LIP\tc\t0\t0\t1"),
            ],
            now,
            true,
        );
        s.route_batch(vec![pet("UNREGISTER\t"), pet(&pos(3))], now, true);
    })?;
    assert_eq!(
        read(&mut out),
        [
            ("".into(), "ACTION\tc\tjump".into()),
            ("pet".into(), pos(2))
        ]
    );
    assert_eq!(r.stats()?.coalesced, 1);
    assert_eq!(r.stats()?.rejected, 4);
    Ok(())
}

#[test]
fn shared_senders_cannot_authorize_captures_or_shutdown() -> Test {
    let (_dir, r, [_, mut reliable, _, mut commands]) = fixture(&[]);
    let control = |command: &str| {
        format!(
            "NATIVE_CONTROL\t{}",
            json!({"character":"a","command":command})
        )
    };
    for cmd in ["snapshot", "shutdown", "motion"] {
        reliable.publish(&encode("peer", &control(cmd), "", "", true))?;
    }
    r.sync()?;
    assert_eq!(r.stats()?.rejected, 2);
    assert_eq!(read(&mut commands), [("".into(), control("motion"))]);
    assert!(r.publish(&control("shutdown"), "", false)?);
    assert!(r.publish(&control("snapshot"), "", false)?);
    r.sync()?;
    assert_eq!(
        read(&mut commands),
        [
            ("".into(), control("shutdown")),
            ("".into(), control("snapshot"))
        ]
    );
    Ok(())
}

#[test]
fn rejection_accounting_does_not_confuse_retired_peers_and_active_protocol_errors() -> Test {
    let (_dir, r, [mut input, mut ctl, _, _]) = fixture(&[]);
    r.own_pet("old".into(), "anon".into(), "default".into())?;
    r.retire_pet("old", false)?;
    ctl.publish(&encode("old", "REGISTER\tPET\tanon", "", "", true))?;
    ctl.publish(&encode("other", "SHUTDOWN", "", "", true))?;
    input.publish(&encode("old", "PEER_POS\t{}", "", "", false))?;
    input.publish("broken frame")?;
    r.sync()?;
    let stats = r.stats()?;
    assert_eq!(stats.rejected_retired, 2);
    assert_eq!(stats.rejected_malformed, 1);
    assert_eq!(stats.rejected_route, 1);
    assert_eq!(stats.rejected, 4);
    Ok(())
}

/// A cancelled select branch must not consume readiness, even when another
/// operation drains the queue before the async owner is polled again.
#[test]
fn async_drain_waits_for_edges_without_a_wait_thread() -> Test {
    use std::future::Future;
    use std::sync::mpsc::{channel, Sender};
    use std::task::Context;
    struct Signal(Sender<()>);
    impl std::task::Wake for Signal {
        fn wake(self: Arc<Self>) {
            self.0.send(()).unwrap();
        }
    }
    let (_dir, r, [_, mut reliable, _, _]) = fixture(&["REGISTER"]);
    let (tx, rx) = channel();
    let waker = Waker::from(Arc::new(Signal(tx)));
    let mut cx = Context::from_waker(&waker);
    let check = || std::pin::pin!(r.ready()).poll(&mut Context::from_waker(&waker));
    // Register and cancel a wait. No subsequent polling until a real
    // reliable registration arrives from another queue handle.
    assert!(check().is_pending());
    r.own_pet("a".into(), "anon".into(), "casual".into())?;
    reliable.publish(&encode("a", "REGISTER\tPET\tanon", "", "", true))?;
    rx.recv_timeout(Duration::from_secs(2))?;
    assert!(matches!(check(), Poll::Ready(Ok(()))));
    assert!(matches!(check(), Poll::Ready(Ok(()))));
    assert_eq!(r.drain()?, [("a".into(), "REGISTER\tPET\tanon".into())]);
    assert!(check().is_pending());
    r.with(|s| s.enqueue("a", "event 1"))?;
    r.with(|s| s.enqueue("a", "event 2"))?;
    rx.recv_timeout(Duration::from_secs(2))?;
    assert!(rx.try_recv().is_err());
    assert_eq!(r.drain()?.len(), 2);
    let mut waiter = std::pin::pin!(r.ready());
    assert!(waiter.as_mut().poll(&mut cx).is_pending());
    r.close();
    rx.recv_timeout(Duration::from_secs(2))?;
    assert!(matches!(
        waiter.as_mut().poll(&mut cx),
        Poll::Ready(Err(crate::Error::Detached))
    ));
    Ok(())
}
