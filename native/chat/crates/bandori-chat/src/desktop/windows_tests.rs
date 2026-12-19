//! Exercises actual Slint actions against an isolated workspace and SQLite database.
use super::*;
use slint::winit_030::winit::{
    event_loop::EventLoop, platform::windows::EventLoopBuilderExtWindows,
};

#[test]
#[ignore = "requires an interactive Windows desktop"]
fn chat_window_interactions() -> Result {
    let mut builder = EventLoop::with_user_event();
    builder.with_any_thread(true);
    slint::BackendSelector::new()
        .renderer_name("software".into())
        .with_winit_event_loop_builder(builder)
        .select()
        .map_err(|e| e.to_string())?;
    let temp = tempfile::tempdir().map_err(|e| e.to_string())?;
    let base = temp.path().to_str().unwrap();
    let args = Args::parse(
        [
            "--chat",
            "--root",
            base,
            "--assets-root",
            base,
            "--character",
            "kasumi",
        ]
        .map(String::from),
    )?;
    let cfg = json!({"models":[{"character":"kasumi"},{"character":"arisa"}],"language":"zh_CN","dark_theme":false,"user_name":"test"});
    std::fs::write(&args.config, cfg.to_string()).unwrap();
    let host = Host::open(&args)?.unwrap();
    let svc = ChatService::open(&args.config, &args.db, &args.base_dir)?;
    let first = svc.new_conversation(&args.group_characters)?;
    for n in 0..35 {
        svc.save_external_reply(&first, &format!("消息 {n}"))?;
    }
    let app = Desktop::new(args, cfg, svc, host)?;
    let (send, recv) = mpsc::channel();
    let dir = temp.path().to_owned();
    slint::Timer::single_shot(Duration::from_millis(200), move || {
        let result =
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| exercise(app, first, &dir)));
        let _ = send.send(result);
        let _ = slint::quit_event_loop();
    });
    slint::run_event_loop_until_quit().map_err(|e| e.to_string())?;
    recv.recv()
        .unwrap()
        .unwrap_or_else(|e| std::panic::resume_unwind(e))
}

fn exercise(mut app: Desktop, first: Conversation, dir: &Path) -> Result {
    let ui = app.ui.clone_strong();
    let action = |app: &mut Desktop, verb: &str, i: i32, text: &str| -> Result {
        ui.invoke_action(verb.into(), i, text.into());
        app.poll()
    };
    assert_eq!(app.active.id, first.id);
    assert_eq!(ui.get_messages().row_count(), 30);
    ui.set_following(false);
    ui.set_scroll_position(0.);
    app.poll()?;
    assert_eq!(ui.get_messages().row_count(), 35);
    exercise_speech_border(&mut app);
    // A right click on selectable message text must reach the message menu.
    app.poll()?;
    ui.set_scroll_position(0.);
    let position = slint::LogicalPosition::new(320., 115.);
    // A simple click must leave both the message and its background intact.
    // Keep the composer (which legitimately loses its blinking caret) outside
    // the compared rectangle.
    let message_pixels = || {
        let win = ui.window();
        let frame = win.take_snapshot().expect("software snapshot");
        let px = |n: f32| (n * win.scale_factor()).round() as usize;
        let w = frame.width() as usize;
        frame
            .as_slice()
            .chunks_exact(w)
            .take(px(132.))
            .skip(px(106.))
            .flat_map(|row| row[px(303.)..px(361.)].iter().copied())
            .collect::<Vec<_>>()
    };
    let before = message_pixels();
    assert!(!before.is_empty());
    let button = slint::platform::PointerEventButton::Left;
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerPressed { position, button });
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerReleased { position, button });
    app.poll()?;
    assert!(
        before == message_pixels(),
        "read-only click changed the rendered message"
    );
    let button = slint::platform::PointerEventButton::Right;
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerPressed { position, button });
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerReleased { position, button });
    app.poll()?;
    assert!(matches!(app.dialog, Dialog::Message(0)));
    assert_eq!(ui.get_popup_kind(), "message-menu");
    assert!(app.popup.is_some());
    action(&mut app, "dismiss", 0, "")?;
    ui.set_draft("@记".into());
    action(&mut app, "draft", 0, "@记")?;
    assert!(ui.get_suggestions().row_count() > 0);
    action(&mut app, "complete", 0, "@记忆")?;
    assert_eq!(ui.get_draft(), "@记忆 ");
    ui.set_draft("".into());
    // Hit-test the composer after layout, through the platform event API.
    let position = slint::LogicalPosition::new(416., 637.);
    let button = slint::platform::PointerEventButton::Left;
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerPressed { position, button });
    ui.window()
        .dispatch_event(slint::platform::WindowEvent::PointerReleased { position, button });
    app.poll()?;
    assert_eq!(ui.get_popup_kind(), "background");
    action(&mut app, "confirm", 0, "仅本对话")?;
    assert_eq!(app.view.svc.background(&first)?, "仅本对话");
    let file = dir.join("attachment.txt");
    std::fs::write(&file, "缓存副本").unwrap();
    action(&mut app, "drop", 0, file.to_str().unwrap())?;
    assert_eq!(ui.get_files().row_count(), 1);
    ui.set_draft("未发送文本".into());
    action(&mut app, "new", 0, "")?;
    assert_ne!(app.active.id, first.id);
    assert!(ui.get_draft().is_empty());
    assert_eq!(ui.get_files().row_count(), 0);
    app.history()?;
    assert!(
        app.popup.is_some(),
        "history should open an independent surface"
    );
    app.switch(first.clone())?;
    assert_eq!(ui.get_draft(), "未发送文本");
    assert_eq!(ui.get_files().row_count(), 1);
    action(&mut app, "detach", 0, "")?;
    action(&mut app, "message-menu", 0, "")?;
    action(&mut app, "choice", 1, "")?;
    assert!(ui.get_messages().row_data(0).unwrap().editing);
    action(&mut app, "edit-commit", 0, "编辑过的消息")?;
    assert_eq!(ui.get_messages().row_data(0).unwrap().body, "编辑过的消息");
    action(&mut app, "picker", 0, "")?;
    assert!(app.popup.is_some());
    action(&mut app, "choice", 0, "")?;
    action(&mut app, "choice", 1, "")?;
    action(&mut app, "confirm", 0, "")?;
    assert!(app.active.is_group());
    action(&mut app, "collapse", 0, "")?;
    assert!(ui.get_collapsed());
    action(&mut app, "collapse", 0, "")?;
    assert!(!ui.get_collapsed());
    app.switch(first)?;
    assert_eq!(ui.get_draft(), "未发送文本");
    action(&mut app, "send", 0, "未发送文本")?;
    let deadline = Instant::now() + Duration::from_secs(5);
    while ui.get_busy() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
        app.poll()?;
    }
    assert!(!ui.get_busy());
    assert_eq!(
        ui.get_draft(),
        "未发送文本",
        "configuration error must retain input"
    );
    crate::compact::exercise_compact(&app.view, &mut app.host)?;
    exercise_editor_lifetime(&mut app)?;
    Ok(())
}

fn exercise_speech_border(app: &mut Desktop) {
    // Feed device events without starting PortAudio or a synthesis server.
    // Adjacent replies are from the same character. The highlight belongs
    // to the message itself, and follows it if history pages are prepended.
    let saved = app.messages[1].clone();
    let target = speech_key(&saved, false);
    let current = || Speaker {
        character: saved.character.clone(),
        message: speech_key(&saved, true),
    };
    assert_ne!(app.rows.row_data(0).unwrap().speech_key, target);
    assert_eq!(app.rows.row_data(1).unwrap().speech_key, target);
    app.speaker = Some(current());
    assert!(app.ui.get_playing_message().is_empty());
    app.voice_event(VoiceEvent::Playing);
    assert_eq!(app.ui.get_playing_message(), speech_key(&saved, true));
    app.bind_saved_speech(&saved);
    assert_eq!(app.ui.get_playing_message(), target);
    app.voice_event(VoiceEvent::PlaybackIdle);
    assert!(app.ui.get_playing_message().is_empty());
    app.voice_event(VoiceEvent::Playing);
    assert_eq!(app.ui.get_playing_message(), target);
    app.voice_event(VoiceEvent::Done);
    assert!(app.ui.get_playing_message().is_empty());
    for terminal in [VoiceEvent::Error("test".into()), VoiceEvent::Cancelled] {
        app.speaker = Some(current());
        app.bind_saved_speech(&saved);
        assert!(app.ui.get_playing_message().is_empty());
        app.voice_event(VoiceEvent::Playing);
        assert_eq!(app.ui.get_playing_message(), target);
        app.voice_event(terminal);
        assert!(app.ui.get_playing_message().is_empty());
    }
    app.speaker = Some(current());
    app.voice_event(VoiceEvent::Playing);
    app.stop_audio();
    assert!(app.ui.get_playing_message().is_empty());
    app.ui.set_status(app.view.ready());
}

fn exercise_editor_lifetime(app: &mut Desktop) -> Result {
    // This fixture has no model endpoint. No network or input device is used.
    let mut cfg = app.view.cfg.clone();
    cfg["computer_use_enabled"] = json!(true);
    cfg["companion_enabled"] = json!(true);
    std::fs::write(&app.view.args.config, cfg.to_string()).unwrap();
    app.event(Event::Settings)?;
    let draft = || Draft {
        body: "test".into(),
        ..Default::default()
    };

    // A close from Slint must revoke access immediately, before poll drains
    // any further host events. The companion process stays alive.
    app.send(draft(), true)?;
    let local = app.reply.as_ref().unwrap().0.clone();
    app.ui.invoke_action("close".into(), 0, "".into());
    assert!(local.is_cancelled());
    app.poll()?;
    assert!(!app.visible);
    let deadline = Instant::now() + Duration::from_secs(3);
    while app.reply.is_some() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
        app.poll()?;
    }
    app.idle()?;
    app.show()?;

    // A queued send for the old profile cannot replace the active user's
    // input, and an in-flight local token must also be revoked on switch.
    app.send(draft(), true)?;
    let previous = app.reply.as_ref().unwrap().0.clone();
    app.ui.invoke_action("send".into(), 0, "stale".into());
    cfg["user_name"] = json!("other");
    std::fs::write(&app.view.args.config, cfg.to_string()).unwrap();
    app.event(Event::Settings)?;
    assert!(previous.is_cancelled());
    app.poll()?;
    assert!(app.reply.is_none() && app.ui.get_draft().is_empty());

    // A device-originated request does not inherit the old editor token.
    let remote = app.view.svc.send_remote(&app.active, "device".into());
    let token = remote.0.clone();
    app.start(remote, None, true);
    app.close(false)?;
    assert!(!app.visible && !token.is_cancelled());
    app.stop();
    Ok(())
}
