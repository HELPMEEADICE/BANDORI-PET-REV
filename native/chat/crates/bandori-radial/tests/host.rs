//! Exercise the real Slint software scene, without a desktop or Qt.
use bandori_radial::host::{Host, Input};
use serde_json::json;
use std::{thread, time::Duration};

fn send(host: &mut Host, cmd: &str, id: &str, request: u64, count: usize) {
    let data = json!({"version":1,"character_id":id,"request_id":request,"x":640,"y":430,
        "locked":false,"items":(0..count).map(|i|json!({"action":format!("test{i}"),"label":"Test",
            "glyph":"2D","enabled":i!=0,"color":[100,0,150]})).collect::<Vec<_>>()});
    assert!(host.command(&format!("{cmd}\t{data}")));
}

#[test]
fn dynamic_sessions_keep_their_own_input_and_lifetime() {
    let mut host = Host::default();
    for n in 1..=25 {
        send(&mut host, "SHOW", "A", n, 3 + n as usize % 2);
        send(&mut host, "CLOSE", "A", n, 0);
    }
    send(&mut host, "SHOW", "A", 26, 4);
    send(&mut host, "SHOW", "B", 27, 3);
    send(&mut host, "CLOSE", "A", 25, 0);
    send(&mut host, "DROP", "B", 26, 0);
    send(&mut host, "SHOW", "A", 24, 1);
    assert_eq!(host.views["A"].request_id, 26);
    thread::sleep(Duration::from_millis(200));
    assert!(host.tick().is_none());
    assert_eq!(host.views["A"].positions().len(), 4);
    assert_eq!(host.views["B"].positions().len(), 3);
    let idle = host.views["B"].revision;
    for _ in 0..100 {
        assert!(host.tick().is_none());
    }
    assert_eq!(host.views["B"].revision, idle);
    let pixels = &host.views["A"].pixels;
    assert_eq!(pixels[3], 0);
    assert_eq!(pixels[(190 * 380 + 190) * 4 + 3], 255);
    assert_eq!(pixels[(80 * 380 + 190) * 4 + 3], 255);
    host.input("A", Input::Move(190., 80.));
    assert_eq!(host.views["A"].cursor(), "forbidden");
    host.input("A", Input::Down);
    host.input("A", Input::Up);
    assert!(host.tick().is_none());
    host.input("A", Input::Move(300., 190.));
    assert_eq!(host.views["A"].cursor(), "pointer");
    host.input("A", Input::Down);
    host.input("A", Input::Up);
    host.input("A", Input::Up);
    assert!(host.tick().is_some());
    thread::sleep(Duration::from_millis(140));
    host.tick();
    assert!(!host.views.contains_key("A"));
    assert_eq!(host.views["B"].revision, idle);
    send(&mut host, "DROP", "A", 26, 0);
    assert!(!host.retained("A"));
    assert!(host.command("SCREENS\t{\"version\":1,\"screens\":[{\"name\":\"retina\",\"geometry\":[0,0,1200,720],\"available\":[0,0,1200,700],\"scale\":2}]}"));
    host.tick();
    assert_eq!(host.views["B"].pixels.len(), 760 * 760 * 4);
    host.input("B", Input::Move(190., 190.));
    host.input("B", Input::Down);
    host.input("B", Input::Down);
    assert!(host.tick().is_some());
    send(&mut host, "SHOW", "B", 28, 5);
    thread::sleep(Duration::from_millis(200));
    assert!(host.tick().is_none());
    assert_eq!(host.views["B"].positions().len(), 5);
    send(&mut host, "DROP", "B", 28, 0);
    assert!(host.views.is_empty());
    assert!(!host.command("EXIT"));
}
