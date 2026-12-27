//! Exercises actual Slint actions against an isolated workspace and SQLite database.
use super::*;
use slint::winit_030::winit::{
    event_loop::EventLoop,
    platform::windows::{EventLoopBuilderExtWindows, WindowAttributesExtWindows},
};

#[test]
#[ignore = "requires an interactive Windows desktop"]
fn chat_window_interactions() -> Result {
    with_chat(exercise)
}

#[test]
#[ignore = "requires an interactive Windows desktop and its own event loop"]
fn chat_window_dictation() -> Result {
    with_chat(|mut app, first, _| {
        let mut cfg = app.view.cfg.clone();
        cfg["asr_enabled"] = json!(true);
        cfg["asr_auto_send"] = json!(true);
        cfg["computer_use_enabled"] = json!(true);
        std::fs::write(&app.view.args.config, cfg.to_string()).unwrap();
        app.event(Event::Settings)?;
        let ui = app.ui.clone_strong();
        assert!(ui.get_mic_enabled());
        // Feed the production event channel without opening a mic or model.
        let start = |app: &mut Desktop| {
            let (token, _) = app.view.svc.import_remote_images(vec![]);
            let (tx, rx) = mpsc::channel();
            app.dictation = Some(Dictation::new(
                &app.view,
                ui.get_draft(),
                (token.clone(), rx),
            ));
            (tx, token)
        };
        ui.set_draft("草稿 ".into());
        let (tx, _) = start(&mut app);
        app.poll()?;
        assert!(ui.get_voice().active && !ui.get_voice().recording);
        let gpu = "Vulkan · NVIDIA GeForce RTX 4060 · FP32";
        tx.send(VoiceEvent::Device(gpu.into())).unwrap();
        tx.send(VoiceEvent::Recording).unwrap();
        tx.send(VoiceEvent::Partial("第一次".into())).unwrap();
        tx.send(VoiceEvent::Partial("第二次".into())).unwrap();
        app.poll()?;
        assert!(ui.get_voice().recording);
        assert_eq!(ui.get_voice().device, gpu);
        assert_eq!(ui.get_voice().preview, "第二次");
        assert_eq!(ui.get_draft(), "草稿 ");
        ui.invoke_action("voice".into(), 0, "".into());
        tx.send(VoiceEvent::Device("CPU · FP32".into())).unwrap();
        tx.send(VoiceEvent::Transcribing).unwrap();
        tx.send(VoiceEvent::Transcribed("最终".into())).unwrap();
        app.poll()?;
        assert!(ui.get_voice().active && !ui.get_voice().recording);
        assert_eq!(ui.get_voice().device, "CPU · FP32");
        assert_eq!(ui.get_draft(), "草稿 ");
        tx.send(VoiceEvent::Done).unwrap();
        app.poll()?;
        assert!(!ui.get_voice().active && app.reply.is_none());
        assert!(ui.get_voice().device.is_empty());
        assert_eq!(ui.get_draft(), "草稿 最终");

        let (tx, token) = start(&mut app);
        tx.send(VoiceEvent::Transcribed("已取消".into())).unwrap();
        tx.send(VoiceEvent::Done).unwrap();
        ui.invoke_action("voice-cancel".into(), 0, "".into());
        app.poll()?;
        assert!(token.is_cancelled());
        assert_eq!(ui.get_draft(), "草稿 最终");
        let (tx, token) = start(&mut app);
        tx.send(VoiceEvent::Transcribed("过期".into())).unwrap();
        tx.send(VoiceEvent::Done).unwrap();
        app.switch(app.view.svc.new_conversation(&first.members)?)?;
        app.poll()?;
        assert!(token.is_cancelled() && ui.get_draft().is_empty());

        let (tx, _) = start(&mut app);
        tx.send(VoiceEvent::Partial("临时文字".into())).unwrap();
        tx.send(VoiceEvent::Error("录音失败".into())).unwrap();
        app.tick();
        assert!(ui.get_draft().is_empty() && !ui.get_voice().active);
        assert_eq!(ui.get_status(), "录音失败");
        let (tx, token) = start(&mut app);
        tx.send(VoiceEvent::Transcribed("停用".into())).unwrap();
        tx.send(VoiceEvent::Done).unwrap();
        cfg["asr_enabled"] = json!(false);
        std::fs::write(&app.view.args.config, cfg.to_string()).unwrap();
        app.event(Event::Settings)?;
        app.poll()?;
        assert!(token.is_cancelled() && !ui.get_mic_enabled());
        assert!(ui.get_draft().is_empty() && app.reply.is_none());
        cfg["asr_enabled"] = json!(true);
        std::fs::write(&app.view.args.config, cfg.to_string()).unwrap();
        app.event(Event::Settings)?;
        let (tx, _) = start(&mut app);
        tx.send(VoiceEvent::Transcribed("自动发送".into())).unwrap();
        tx.send(VoiceEvent::Done).unwrap();
        app.poll()?;
        assert!(app.reply.is_some());
        assert!(app.sender.computer.borrow().is_none());
        assert_eq!(app.submitted.as_ref().unwrap().body, "自动发送");
        assert!(tx.send(VoiceEvent::Done).is_err());
        app.stop();
        Ok(())
    })
}

#[test]
#[ignore = "requires an interactive Windows desktop and its own event loop"]
fn chat_window_direct_composition() -> Result {
    with_chat(|mut app, _, _| {
        check_composition(&app.ui);
        app.view.cfg["chat_window_normal_window"] = json!(true);
        app.settings();
        check_composition(&app.ui);
        app.view.cfg["chat_window_normal_window"] = json!(false);
        app.settings();
        check_composition(&app.ui);
        app.view.cfg["companion_enabled"] = json!(true);
        app.close(false)?;
        app.show()?;
        check_composition(&app.ui);
        Ok(())
    })
}

#[test]
#[ignore = "requires an interactive Windows desktop and its own event loop"]
fn chat_window_resize_grip() -> Result {
    use slint::platform::{PointerEventButton::Left, WindowEvent::*};
    with_prepared_chat(
        |ui| {
            let win = ui.window();
            // Native cursor updates can otherwise overwrite the simulated drag.
            win.on_winit_window_event(|_, event| match event {
                WindowEvent::CursorMoved { .. } => EventResult::PreventDefault,
                _ => EventResult::Propagate,
            });
            let position = slint::LogicalPosition::new(867., 667.);
            win.dispatch_event(PointerPressed {
                position,
                button: Left,
            });
            for delta in 1..=80 {
                let position =
                    slint::LogicalPosition::new(867. + delta as f32, 667. + delta as f32);
                win.dispatch_event(PointerMoved { position });
            }
        },
        |app, _, _| {
            let win = app.ui.window();
            let scale = win.scale_factor();
            let client = || win.with_winit_window(|raw| raw.inner_size()).unwrap();
            let size = client();
            let visible = ((960. * scale).round() as u32, (760. * scale).round() as u32);
            assert!(app.ui.get_resizing());
            assert_eq!(app.ui.get_chat_width().round(), 960.);
            assert_eq!(app.ui.get_chat_height().round(), 760.);
            assert!(size.width >= visible.0 && size.height >= visible.1);
            let frame = win.take_snapshot().unwrap();
            assert_eq!((frame.width(), frame.height()), (size.width, size.height));
            let alpha = |x, y| frame.as_slice()[(y * size.width + x) as usize].a;
            assert_eq!(alpha(visible.0 - 6, visible.1 / 2), 255);
            assert_eq!(alpha(visible.0 / 2, visible.1 - 6), 255);
            assert_eq!(alpha(size.width - 1, size.height - 1), 0);
            let bottom = app.ui.get_page_height() - app.ui.get_scroll_height();
            assert!((app.ui.get_scroll_position() - bottom).abs() < 1.);
            // Shrink without reallocating the surface, then release outside
            // the moved grip and check that no spare space remains.
            let position = slint::LogicalPosition::new(500., 400.);
            win.dispatch_event(PointerMoved { position });
            assert_eq!(client(), size);
            assert_eq!(app.ui.get_chat_width(), 720.);
            assert_eq!(app.ui.get_chat_height(), 600.);
            win.dispatch_event(PointerReleased {
                position,
                button: Left,
            });
            assert!(!app.ui.get_resizing());
            assert_eq!(client().width, (720. * scale).round() as u32);
            assert_eq!(client().height, (600. * scale).round() as u32);
            Ok(())
        },
    )
}

#[test]
#[ignore = "requires an interactive Windows desktop and its own event loop"]
fn chat_window_interrupted_resize() -> Result {
    use slint::platform::{PointerEventButton::Left, WindowEvent::*};
    with_chat(|app, _, _| {
        let win = app.ui.window();
        let scale = win.scale_factor();
        win.dispatch_event(PointerPressed {
            position: slint::LogicalPosition::new(867., 667.),
            button: Left,
        });
        win.dispatch_event(PointerMoved {
            position: slint::LogicalPosition::new(907., 697.),
        });
        assert!(app.ui.get_resizing());
        // Losing focus ends capture before a possible late release.
        app.ui.invoke_finish_resize();
        let position = slint::LogicalPosition::new(720., 580.);
        win.dispatch_event(PointerMoved { position });
        win.dispatch_event(PointerReleased {
            position,
            button: Left,
        });
        let actual = win.with_winit_window(|raw| raw.inner_size()).unwrap();
        assert_eq!(actual.width, (920. * scale).round() as u32);
        assert_eq!(actual.height, (710. * scale).round() as u32);
        assert!(!app.ui.get_resizing());
        Ok(())
    })
}

fn with_chat(exercise: fn(Desktop, Conversation, &Path) -> Result) -> Result {
    with_prepared_chat(|_| {}, exercise)
}

fn with_prepared_chat(
    prepare: fn(&ChatWindow),
    exercise: fn(Desktop, Conversation, &Path) -> Result,
) -> Result {
    chat_ui::configure_wgpu();
    let mut builder = EventLoop::with_user_event();
    builder.with_any_thread(true);
    chat_ui::chat_backend(|attrs| {
        attrs
            .with_undecorated_shadow(false)
            .with_drag_and_drop(false)
    })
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
    // Cold GPU initialization can outlast a timer started before the event loop.
    slint::spawn_local(async move {
        let _ = app.ui.window().winit_window().await;
        prepare(&app.ui);
        slint::Timer::single_shot(Duration::from_millis(200), move || {
            let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                exercise(app, first, &dir)
            }));
            let _ = send.send(result);
            let _ = slint::quit_event_loop();
        });
    })
    .map_err(|e| e.to_string())?;
    slint::run_event_loop_until_quit().map_err(|e| e.to_string())?;
    recv.recv()
        .unwrap()
        .unwrap_or_else(|e| std::panic::resume_unwind(e))
}

fn check_composition(ui: &ChatWindow) {
    use slint::winit_030::winit::raw_window_handle::{HasWindowHandle, RawWindowHandle};
    use windows::Win32::{
        Foundation::HWND,
        Graphics::Gdi::{GetWindowRgnBox, RGN_ERROR},
        UI::WindowsAndMessaging::{GetWindowLongW, GWL_EXSTYLE, WS_EX_NOREDIRECTIONBITMAP},
    };
    assert_eq!(
        std::env::var("WGPU_DX12_PRESENTATION_SYSTEM").unwrap(),
        "DxgiFromVisual"
    );
    ui.window()
        .with_winit_window(|raw| {
            let RawWindowHandle::Win32(handle) = raw.window_handle().unwrap().as_raw() else {
                panic!("expected a Win32 window");
            };
            let hwnd = HWND(handle.hwnd.get() as _);
            // Inspect a live HWND. The compositor must receive the full rectangle.
            unsafe {
                let style = GetWindowLongW(hwnd, GWL_EXSTYLE) as u32;
                assert_ne!(style & WS_EX_NOREDIRECTIONBITMAP.0, 0);
                assert_eq!(GetWindowRgnBox(hwnd, &mut Default::default()), RGN_ERROR);
            }
        })
        .unwrap();
}

fn exercise(mut app: Desktop, first: Conversation, dir: &Path) -> Result {
    let ui = app.ui.clone_strong();
    let action = |app: &mut Desktop, verb: &str, i: i32, text: &str| -> Result {
        ui.invoke_action(verb.into(), i, text.into());
        app.poll()
    };
    assert_eq!(app.active.id, first.id);
    assert_eq!(ui.get_messages().row_count(), 30);
    assert!(ui.get_messages().iter().all(|line| !line.animate_entry));
    assert!(app.live_line(&app.messages[0], true).animate_entry);
    ui.set_following(false);
    assert!(!app.live_line(&app.messages[0], true).animate_entry);
    ui.set_scroll_position(0.);
    app.poll()?;
    assert_eq!(ui.get_messages().row_count(), 35);
    assert!(ui.get_messages().iter().all(|line| !line.animate_entry));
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
    assert!(matches!(&app.dialog, Dialog::Message(0, text) if text.is_empty()));
    assert_eq!(ui.get_popup_kind(), "message-menu");
    assert!(app.popup.is_some());
    action(&mut app, "dismiss", 0, "")?;
    exercise_partial_selection(&mut app)?;
    exercise_source_popup(&mut app)?;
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
    exercise_browser_drops(&mut app)?;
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

fn exercise_partial_selection(app: &mut Desktop) -> Result {
    use slint::platform::{PointerEventButton::*, WindowEvent::*};
    let ui = app.ui.clone_strong();
    let rows = ui.get_messages();
    let original = rows.row_data(0).unwrap();
    let mut message = original.clone();
    message.body = "第一行文字\n第二行文字".into();
    rows.set_row_data(0, message);
    let win = ui.window();
    let before = win.take_snapshot().unwrap();
    let scroll = ui.get_scroll_position();
    // Drag backwards across a line break in a scrollable history. The
    // highlight must be visible and the menu must retain only the selection.
    let start = slint::LogicalPosition::new(359., 133.);
    let end = slint::LogicalPosition::new(333., 115.);
    win.dispatch_event(PointerPressed {
        position: start,
        button: Left,
    });
    win.dispatch_event(PointerMoved { position: end });
    win.dispatch_event(PointerReleased {
        position: end,
        button: Left,
    });
    assert_eq!(ui.get_scroll_position(), scroll);
    let after = win.take_snapshot().unwrap();
    let px = |n: f32| (n * win.scale_factor()).round() as usize;
    let selected = px(112.) * before.width() as usize + px(344.);
    assert_ne!(before.as_slice()[selected], after.as_slice()[selected]);
    for event in [
        PointerPressed {
            position: end,
            button: Right,
        },
        PointerReleased {
            position: end,
            button: Right,
        },
    ] {
        win.dispatch_event(event);
    }
    app.poll()?;
    assert!(matches!(&app.dialog, Dialog::Message(0, text) if text == "行文字\n第二行文"));
    app.dismiss();
    rows.set_row_data(0, original);
    Ok(())
}

fn exercise_source_popup(app: &mut Desktop) -> Result {
    use slint::platform::{Key, PointerEventButton, WindowEvent};

    let title = "上海天气预报，最高气温和最低气温".repeat(8);
    let url = format!("https://example.invalid/{}", "forecast".repeat(40));
    let trace = json!({"web_search_sources":[{"title":title,"url":url}]});
    let saved = std::mem::replace(&mut app.messages[0].tool_trace, trace);
    app.action("source", 0, "0")?;
    app.messages[0].tool_trace = saved;
    assert!(matches!(&app.dialog, Dialog::Source(t, u) if t == &title && u == &url));
    let popup = app.popup.as_ref().expect("independent source flyout");
    let rows = popup.get_rows();
    assert_eq!(rows.row_count(), 3);
    assert!(rows.iter().all(|row| row.enabled));
    assert_eq!(rows.row_data(0).unwrap().title, title.as_str());
    assert_eq!(rows.row_data(0).unwrap().detail, url.as_str());

    // Intercept choices before they can open a browser or modify the clipboard.
    let (tx, rx) = mpsc::channel();
    popup.on_action(move |kind, index, _| tx.send((kind, index)).unwrap());
    let win = popup.window();
    // A newly opened WGPU popup has no render surface until the next event
    // loop turn. Read its layout bindings directly for synchronous hit tests.
    let (w, h) = (popup.get_target_width(), popup.get_target_height());
    assert!(w <= 360. && h <= 150., "oversized source popup {w} x {h}");
    // The two 28 DIP highlights have a 32 DIP pitch and a 5 DIP bottom margin.
    for (index, y) in [(0, 20.), (1, h - 51.), (2, h - 19.)] {
        let position = slint::LogicalPosition::new(w / 2., y);
        let button = PointerEventButton::Left;
        win.dispatch_event(WindowEvent::PointerPressed { position, button });
        win.dispatch_event(WindowEvent::PointerReleased { position, button });
        assert_eq!(rx.try_recv().unwrap(), ("choice".into(), index));
    }
    for key in [Key::Home, Key::DownArrow, Key::Return] {
        win.dispatch_event(WindowEvent::KeyPressed { text: key.into() });
        win.dispatch_event(WindowEvent::KeyReleased { text: key.into() });
    }
    assert_eq!(rx.try_recv().unwrap(), ("choice".into(), 1));
    // A narrow work area must constrain the preview without hiding commands.
    popup.set_work_width(280.);
    assert_eq!(popup.get_target_width(), 280.);
    assert!(popup.get_target_height() <= 150.);
    // File attachments use the same menu with two plain commands and no URL.
    popup.set_rows(model(vec![item("复制路径"), item("在文件夹中显示")]));
    win.dispatch_event(WindowEvent::PointerMoved {
        position: slint::LogicalPosition::new(5., 5.),
    });
    assert_eq!(popup.get_target_height(), 70.);
    win.dispatch_event(WindowEvent::KeyPressed {
        text: Key::Escape.into(),
    });
    assert_eq!(rx.try_recv().unwrap(), ("dismiss".into(), 0));
    app.dismiss();
    Ok(())
}

fn exercise_browser_drops(app: &mut Desktop) -> Result {
    let ui = app.ui.clone_strong();
    assert!(
        matches!(app.drop_target, Some(Ok(_))),
        "register the native drop target"
    );
    ui.set_draft("配图".into());
    // Run a full browser action through the public-address guard. This
    // literal must fail before connecting and must not leak the signed query.
    ui.set_drop_active(true);
    assert!(app.sender.drop_browser(&browser_drop::BrowserDrop {
        html: r#"<img src="http://127.0.0.1/private?token=do-not-print">"#.into(),
        ..Default::default()
    }));
    // A second drop before the next tick must be queued, not substituted.
    assert!(app.sender.drop_browser(&browser_drop::BrowserDrop {
        text: "http://[::1]/second.png".into(),
        ..Default::default()
    }));
    ui.invoke_action("send".into(), 0, ui.get_draft());
    app.poll()?;
    assert!(ui.get_import_status().contains("/2"));
    assert!(!ui.get_drop_active());
    assert!(!ui.get_busy() && app.reply.is_none());
    let deadline = Instant::now() + Duration::from_secs(3);
    while app.imports.is_some() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(5));
        app.poll()?;
    }
    assert!(app.imports.is_none());
    assert!(ui.get_status().contains("无法添加网页图片"));
    assert!(!ui.get_status().contains("do-not-print"));
    assert_eq!(ui.get_draft(), "配图");
    assert!(app.files.is_empty());

    // Hold a download open without using a real network connection. Feed the
    // same checked, managed images the worker would send to the editor.
    let mut png = std::io::Cursor::new(Vec::new());
    image::DynamicImage::new_rgb8(6, 4)
        .write_to(&mut png, image::ImageFormat::Png)
        .unwrap();
    let svc = app.view.svc.clone();
    let staged = || svc.stage_image("网页配图", png.get_ref());
    let (token, _) = svc.import_remote_images(vec![]);
    let (tx, rx) = mpsc::channel();
    app.imports = Some(imports::ImageImports::new((token, rx), 2));
    tx.send(staged()).unwrap();
    app.poll()?;
    assert_eq!(ui.get_files().row_count(), 1);
    assert_eq!(ui.get_files().row_data(0).unwrap().avatar.size().width, 6);
    assert_eq!(app.files[0]["name"], "网页配图.png");
    assert!(ui.get_import_status().contains("2/2"));
    ui.invoke_action("send".into(), 0, ui.get_draft());
    app.poll()?;
    assert!(app.reply.is_none() && ui.get_draft() == "配图");
    tx.send(Err("第二张图片无效".into())).unwrap();
    app.poll()?;
    assert!(ui.get_import_status().is_empty());
    assert!(ui.get_status().contains("第二张图片无效"));
    assert_eq!(ui.get_files().row_count(), 1);
    app.action("detach", 0, "")?;

    // A later successful batch replaces the failure hint and waits for the
    // user to send. It must not inherit the Enter pressed while importing.
    let (token, _) = svc.import_remote_images(vec![]);
    let (tx, rx) = mpsc::channel();
    app.imports = Some(imports::ImageImports::new((token, rx), 1));
    tx.send(staged()).unwrap();
    app.poll()?;
    assert!(ui.get_import_status().is_empty());
    assert_eq!(ui.get_status(), app.view.ready());
    assert!(ui.get_files().row_count() == 1 && app.reply.is_none());
    assert_eq!(ui.get_draft(), "配图");
    app.action("detach", 0, "")?;

    // Switch before accepting an already downloaded image. No stale
    // thumbnail or managed file may survive in either conversation.
    let dir = app.view.args.data_dir.join("chat_attachments");
    let copies = || std::fs::read_dir(&dir).unwrap().count();
    let before = copies();
    let (token, _) = svc.import_remote_images(vec![]);
    let (tx, rx) = mpsc::channel();
    app.imports = Some(imports::ImageImports::new((token.clone(), rx), 1));
    tx.send(staged()).unwrap();
    assert_eq!(copies(), before + 1);
    let first = app.active.clone();
    app.switch(svc.new_conversation(&first.members)?)?;
    app.poll()?;
    assert!(token.is_cancelled() && app.imports.is_none());
    assert_eq!(copies(), before);
    assert!(app.files.is_empty() && ui.get_draft().is_empty());
    app.switch(first)?;
    assert!(app.files.is_empty() && ui.get_draft() == "配图");
    ui.set_draft("".into());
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
    app.send(draft(), Submission::Editor)?;
    let local = app.reply.as_ref().unwrap().0.clone();
    app.ui.invoke_action("close".into(), 0, "".into());
    assert!(local.is_cancelled());
    app.poll()?;
    assert!(!app.visible);
    assert!(app.drop_target.is_none());
    let deadline = Instant::now() + Duration::from_secs(3);
    while app.reply.is_some() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
        app.poll()?;
    }
    app.idle()?;
    app.show()?;
    app.poll()?;
    assert!(
        matches!(app.drop_target, Some(Ok(_))),
        "restore drop target on reopen"
    );

    // A queued send for the old profile cannot replace the active user's
    // input, and an in-flight local token must also be revoked on switch.
    app.send(draft(), Submission::Editor)?;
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
