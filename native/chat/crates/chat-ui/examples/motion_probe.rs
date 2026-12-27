//! Synthetic input-to-snapshot and frame interval probe. No IPC, user data or network.
use chat_ui::{
    slint::{self, platform::WindowEvent, ComponentHandle, Model, Timer, TimerMode, VecModel},
    ChatLine, ChatWindow, CompactWindow,
};
use std::{
    rc::Rc,
    time::{Duration, Instant},
};

fn summarize(label: &str, samples: &mut [u128]) {
    samples.sort_unstable();
    println!(
        "{label} n={} p50={}us p95={}us",
        samples.len(),
        samples[samples.len() / 2],
        samples[samples.len() * 95 / 100]
    );
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    chat_ui::configure_wgpu();
    chat_ui::chat_backend(std::convert::identity).select()?;
    let chat = ChatWindow::new()?;
    chat_ui::install_chat(&chat);
    let minis = [CompactWindow::new()?, CompactWindow::new()?];
    for mini in &minis {
        chat_ui::install_compact(mini);
        mini.window()
            .set_position(slint::PhysicalPosition::new(-8000, -8000));
        mini.set_answer("准备开始练习".into());
        mini.show()?;
    }
    chat.window()
        .set_position(slint::PhysicalPosition::new(-8000, -8000));
    chat.on_tr(|s| s);
    let rows = Rc::new(VecModel::from(
        (0..120)
            .map(|i| ChatLine {
                mine: i % 2 == 0,
                author: "测试".into(),
                initials: "测".into(),
                body: format!("第 {i} 条消息，今天也要一起练习。\n从第一小节开始吧！").into(),
                ..Default::default()
            })
            .collect::<Vec<_>>(),
    ));
    chat.set_messages(rows.clone().into());
    chat.show()?;
    let timer = Rc::new(Timer::default());
    let ticker = timer.clone();
    Timer::single_shot(Duration::from_millis(950), move || {
        chat.invoke_scroll_bottom();
        let _ = chat.window().take_snapshot().unwrap();
        println!("idle");
        Timer::single_shot(Duration::from_secs(3), move || {
            println!("running");
            chat.set_following(false);
            let mut i = 0;
            let mut prev = Instant::now();
            let mut intervals = Vec::new();
            let mut latency = Vec::new();
            ticker.start(TimerMode::Repeated, Duration::from_millis(16), move || {
                let frame = Instant::now();
                let phase = i / 100;
                let n = i % 100;
                if n == 0 {
                    if phase == 1 {
                        chat.invoke_scroll_bottom();
                        chat.invoke_focus_editor();
                        rows.push(ChatLine {
                            streaming: true,
                            ..Default::default()
                        });
                    }
                    intervals.clear();
                    latency.clear();
                }
                if phase == 0 {
                    chat.set_scroll_position(-44. * (n + 1) as f32);
                } else {
                    let cycle = n % 25;
                    let mut row = rows.row_data(120).unwrap();
                    row.body = "继续练习。".repeat(cycle + 1).into();
                    if cycle == 0 || cycle == 20 {
                        chat.set_busy(cycle == 0);
                        for mini in &minis {
                            mini.set_busy(cycle == 0);
                        }
                    }
                    for mini in &minis {
                        mini.set_answer(row.body.clone());
                    }
                    rows.set_row_data(120, row);
                }
                let dispatch = Instant::now();
                if phase == 1 {
                    chat.window()
                        .dispatch_event(WindowEvent::KeyPressed { text: "测".into() });
                    chat.window()
                        .dispatch_event(WindowEvent::KeyReleased { text: "测".into() });
                }
                let _ = chat.window().take_snapshot().unwrap();
                if n >= 5 {
                    intervals.push(frame.duration_since(prev).as_micros());
                    latency.push(dispatch.elapsed().as_micros());
                }
                prev = frame;
                if n == 99 {
                    summarize(
                        if phase == 0 {
                            "scroll_interval"
                        } else {
                            "stream_interval"
                        },
                        &mut intervals,
                    );
                    summarize(
                        if phase == 0 {
                            "scroll_snapshot"
                        } else {
                            "key_to_snapshot"
                        },
                        &mut latency,
                    );
                    if phase == 1 {
                        assert_eq!(chat.get_draft().chars().count(), 100);
                        slint::quit_event_loop().unwrap();
                    }
                }
                i += 1;
            });
        });
    });
    slint::run_event_loop()?;
    Ok(())
}
