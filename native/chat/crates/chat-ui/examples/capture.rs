//! Render synthetic chat scenes for tools/chat_visual/capture.py without loading
//! accounts, models, user settings, chat history, IPC or network clients.
use chat_ui::{
    slint::{
        self, Color, ComponentHandle, Image, ModelRc, SharedPixelBuffer, SharedString, Timer,
        VecModel,
    },
    ChatLine, ChatWindow, CompactWindow, LandmarkProbe, ListEntry, Palette, PopupSurface,
};
use serde_json::{json, Value};
use std::{cell::RefCell, collections::BTreeMap, env, fs, path::PathBuf, rc::Rc, time::Duration};

const QUESTION: &str = "下周六下午三点，一起去练习室吧！";
const REPLY: &str = "好呀！我会带上吉他。\n这次从第一小节开始，一起练习新歌吧！";
const SCENES: &[(&str, &str)] = &[
    ("messages", "ChatWindow"),
    ("drop", "ChatWindow"),
    ("attachment", "ChatWindow"),
    ("group", "ChatWindow"),
    ("collapsed", "ChatWindow"),
    ("reasoning", "ChatWindow"),
    ("reasoning-toggle", "ChatWindow"),
    ("edit", "ChatWindow"),
    ("picker", "NewChatPickerMenu"),
    ("history", "ConversationHistoryMenu"),
    ("sidebar-menu", "GroupChatContextMenu"),
    ("rename", "GroupRenameDialog"),
    ("background", "TemporaryBackgroundDialog"),
    ("source", "SearchSourcePopup"),
    ("preview", "ImagePreviewDialog"),
    ("compact", "CompactAIWindow"),
    ("passive", "CompactAIWindow"),
    ("ephemeral", "CompactAIWindow"),
];

fn entries(items: Vec<ListEntry>) -> ModelRc<ListEntry> {
    ModelRc::new(VecModel::from(items))
}
fn entry(title: &str, detail: &str, badge: &str, selected: bool) -> ListEntry {
    ListEntry {
        title: title.into(),
        detail: detail.into(),
        badge: badge.into(),
        selected,
        ..Default::default()
    }
}
fn sample() -> Image {
    let rgb = [0x34u8, 0x79, 0xa8].repeat(320 * 180);
    Image::from_rgb8(SharedPixelBuffer::clone_from_slice(&rgb, 320, 180))
}
fn resize(win: &slint::Window, w: f32, h: f32) {
    let px = |n: f32| (win.scale_factor() * n).round() as u32;
    win.set_size(slint::PhysicalSize::new(px(w), px(h)));
}

fn conversation(chat: &ChatWindow, name: &str) {
    let group = name == "group";
    let collapsed = matches!(
        name,
        "collapsed" | "reasoning" | "reasoning-toggle" | "edit"
    );
    let reasoning = matches!(name, "reasoning" | "reasoning-toggle" | "edit");
    chat.set_collapsed(collapsed);
    chat.set_framed(group);
    chat.set_drop_active(name == "drop");
    chat.set_name(
        if group {
            "群聊：户山香澄、市谷有咲：Poppin'Party练习室"
        } else {
            "户山香澄"
        }
        .into(),
    );
    chat.set_initial(if group { "群" } else { "户" }.into());
    chat.set_status("未配置".into());
    chat.set_draft(
        if name == "attachment" {
            "第一行\n第二行\n第三行\n第四行\n第五行"
        } else {
            ""
        }
        .into(),
    );
    chat.set_files(entries(if name == "attachment" {
        vec![ListEntry {
            title: "附件.png".into(),
            initials: "image".into(),
            avatar: sample(),
            ..Default::default()
        }]
    } else {
        vec![]
    }));
    let mut rows = vec![];
    for (i, (name, stamp)) in [
        ("私聊", ""),
        ("户山香澄", "04-03 14:05"),
        ("市谷有咲", "04-02 14:05"),
        ("花园多惠", "04-01 14:05"),
        ("群聊", ""),
        ("市谷有咲、户山香澄：双人练习室", "04-03 14:04"),
    ]
    .iter()
    .enumerate()
    {
        rows.push(ListEntry {
            title: (*name).into(),
            heading: stamp.is_empty(),
            initials: name.chars().next().unwrap().to_string().into(),
            detail: format!(
                "{stamp}  {}",
                if i == 5 {
                    QUESTION.to_owned()
                } else {
                    REPLY.replace('\n', " ")
                }
            )
            .into(),
            selected: i == if group { 5 } else { 1 },
            badge: if i == 5 { "群聊" } else { "私聊" }.into(),
            ..Default::default()
        });
    }
    chat.set_sidebar_items(entries(rows));
    let mut lines = vec![
        ChatLine {
            author: "你".into(),
            initials: "你".into(),
            body: QUESTION.into(),
            mine: true,
            color: Color::from_rgb_u8(228, 0, 79),
            time: "14:04".into(),
            ..Default::default()
        },
        ChatLine {
            author: "户山香澄".into(),
            initials: "户".into(),
            body: REPLY.into(),
            color: Color::from_rgb_u8(98, 100, 167),
            time: "14:05".into(),
            ..Default::default()
        },
    ];
    if group {
        lines.push(ChatLine {
            author: "市谷有咲".into(),
            initials: "市".into(),
            body: "记得带上谱子。".into(),
            color: Color::from_rgb_u8(98, 100, 167),
            time: "14:06".into(),
            ..Default::default()
        });
    }
    if reasoning {
        lines[1].reasoning = "时间和地点已经确定。".into();
        lines[1].sources = ModelRc::new(VecModel::from(vec!["1".into()]));
        lines[1].reasoning_open = name != "reasoning";
        lines[1].editing = name == "edit";
    }
    chat.set_messages(ModelRc::new(VecModel::from(lines)));
    // Changing the OS frame schedules a client-area resize on Windows.
    // Apply the requested logical size after that event has been processed.
    let weak = chat.as_weak();
    Timer::single_shot(Duration::from_millis(90), move || {
        let chat = weak.unwrap();
        if collapsed {
            resize(chat.window(), 420., 620.);
        } else {
            resize(chat.window(), 880., 680.);
        }
    });
}

fn popup(surface: &PopupSurface, name: &str) {
    let (title, val, confirm, rows) = match name {
        "picker" => (
            "选择角色",
            "",
            "打开私聊",
            vec![
                entry("户山香澄", "kasumi", "Poppin'Party", true),
                entry("市谷有咲", "arisa", "", false),
                entry("花园多惠", "tae", "", false),
            ],
        ),
        "history" => (
            "对话历史",
            "",
            "",
            vec![
                entry("修改头像...", "", "", false),
                entry("恢复默认头像", "", "", false),
                entry("修改群聊名称", "", "", false),
                entry("新对话", "", "", false),
                entry(QUESTION, "04-03 14:05", "delete", true),
            ],
        ),
        "sidebar-menu" => (
            "群聊",
            "",
            "",
            vec![
                entry("修改群聊名称", "", "", false),
                entry("修改头像", "", "", false),
                entry("恢复默认头像", "", "", false),
                entry("置顶聊天", "", "", false),
                entry("删除聊天", "", "", false),
            ]
            .into_iter()
            .map(|row| ListEntry {
                enabled: true,
                ..row
            })
            .collect(),
        ),
        "rename" => ("修改群聊名称", "练习室", "保存", vec![]),
        "background" => ("临时背景", "周六下午，大家在练习室集合。", "保存", vec![]),
        "source" => (
            "来源",
            "",
            "",
            vec![entry(
                "练习笔记",
                "https://example.invalid/notes",
                "",
                false,
            )],
        ),
        "preview" => ("附件.png", "", "", vec![]),
        _ => unreachable!(),
    };
    surface.set_value(val.into());
    surface.set_rows(entries(rows));
    surface.set_heading(title.into());
    surface.set_confirm(confirm.into());
    if name == "preview" {
        // Same synthetic desktop work area as the original Windows capture.
        let scale = surface.window().scale_factor();
        surface.set_work_width((2560. / scale).round());
        surface.set_work_height((1540. / scale).round());
        surface.set_preview(sample());
    } else {
        surface.set_work_width(880.);
        surface.set_work_height(680.);
    }
    surface.set_kind(name.into());
    // Let the model repeaters materialize before measuring the menu contents.
    let weak = surface.as_weak();
    Timer::single_shot(Duration::from_millis(90), move || {
        let surface = weak.unwrap();
        resize(
            surface.window(),
            surface.get_target_width(),
            surface.get_target_height(),
        );
    });
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let dir = PathBuf::from(env::args_os().nth(1).expect("capture OUTPUT [dark]"));
    fs::create_dir_all(&dir)?;
    let dark = env::args().nth(2).as_deref() == Some("dark");
    let text: Value = serde_json::from_str(include_str!("../../../../../lang/zh_CN.json"))?;
    let tr = move |key: SharedString| {
        text[format!("ChatWindow.{key}")]
            .as_str()
            .unwrap_or_default()
            .into()
    };
    let chat = ChatWindow::new()?;
    let mini = CompactWindow::new()?;
    let surface = PopupSurface::new()?;
    chat_ui::install_chat(&chat);
    chat_ui::install_compact(&mini);
    chat_ui::install_popup(&surface);
    chat.global::<Palette>().set_dark(dark);
    surface.global::<Palette>().set_dark(dark);
    chat.on_tr(tr.clone());
    surface.on_tr(tr);
    mini.set_answer(QUESTION.into());
    mini.set_placeholder("输入消息".into());
    for window in [chat.window(), mini.window(), surface.window()] {
        window.set_position(slint::PhysicalPosition::new(-8000, -8000));
    }
    conversation(&chat, "messages");
    chat.show()?;
    let weak = chat.as_weak();
    let other = mini.as_weak();
    let menu = surface.as_weak();
    let landmarks = Rc::new(RefCell::new(Vec::new()));
    for probe in [
        chat.global::<LandmarkProbe>(),
        mini.global::<LandmarkProbe>(),
        surface.global::<LandmarkProbe>(),
    ] {
        let output = landmarks.clone();
        probe.on_measured(move |key, x, y, w, h| {
            output
                .borrow_mut()
                .push((key.to_string(), [x, y, x + w, y + h]));
        });
    }
    let timer = Timer::default();
    let stage = std::cell::Cell::new(0);
    let last_size = std::cell::Cell::new(None);
    let attempts = std::cell::Cell::new(0);
    timer.start(
        slint::TimerMode::Repeated,
        Duration::from_millis(155),
        move || {
            let chat = weak.unwrap();
            let mini = other.unwrap();
            let surface = menu.unwrap();
            let tick = stage.get();
            stage.set(tick + 1);
            let step = tick / 2;
            let (scene, control) = SCENES[step];
            let win = match control {
                "ChatWindow" => chat.window(),
                "CompactAIWindow" => mini.window(),
                _ => surface.window(),
            };
            // A native frame switch can briefly report the decorated outer
            // size as the client size. Do not mix those bounds with a later
            // screenshot. Require stable consecutive window measurements.
            attempts.set(attempts.get() + 1);
            assert!(attempts.get() <= 12, "Unstable client area for {scene}");
            let observed = Some(win.size());
            if last_size.replace(observed) != observed {
                stage.set(step * 2);
                return;
            }
            if tick.is_multiple_of(2) {
                landmarks.borrow_mut().clear();
                let probe = match control {
                    "ChatWindow" => chat.global::<LandmarkProbe>(),
                    "CompactAIWindow" => mini.global::<LandmarkProbe>(),
                    _ => surface.global::<LandmarkProbe>(),
                };
                probe.set_revision(probe.get_revision() + 1);
                return;
            }
            let pixels = win.take_snapshot().expect("renderer snapshot unavailable");
            let (w, h) = (pixels.width(), pixels.height());
            if last_size.get() != Some(slint::PhysicalSize::new(w, h)) {
                stage.set(step * 2);
                return;
            }
            attempts.set(0);
            image::save_buffer(
                dir.join(format!("{scene}.png")),
                pixels.as_bytes(),
                w,
                h,
                image::ColorType::Rgba8,
            )
            .unwrap();
            let mut controls = BTreeMap::<String, Vec<[i32; 4]>>::new();
            controls.insert(control.to_owned(), vec![[0, 0, w as i32, h as i32]]);
            for (name, coords) in landmarks.borrow_mut().drain(..) {
                controls
                    .entry(name)
                    .or_default()
                    .push(coords.map(|n| (n * win.scale_factor()).round() as i32));
            }
            for boxes in controls.values_mut() {
                boxes.sort_by_key(|r| (r[1], r[0]));
            }
            let metadata = json!({"scene":scene,"scale":(win.scale_factor()*100.).round() as u32,
            "theme":if dark{"dark"}else{"light"},"lang":"zh_CN","size":[w,h],
            "backend":env::var("SLINT_BACKEND").unwrap_or_default(),
            "controls":controls});
            fs::write(
                dir.join(format!("{scene}.json")),
                serde_json::to_vec_pretty(&metadata).unwrap(),
            )
            .unwrap();
            println!("{scene}: {w} x {h}");
            let Some(&(next, kind)) = SCENES.get(step + 1) else {
                slint::quit_event_loop().unwrap();
                return;
            };
            match kind {
                "ChatWindow" => conversation(&chat, next),
                "CompactAIWindow" => {
                    if control != kind {
                        mini.show().unwrap();
                        surface.hide().unwrap();
                    }
                    mini.set_speech(next != "compact");
                    mini.set_passive(next == "passive");
                    resize(
                        mini.window(),
                        320.,
                        match next {
                            "compact" => 107.,
                            "passive" => 94.,
                            _ => 141.,
                        },
                    );
                }
                _ => {
                    if control == "ChatWindow" {
                        surface.show().unwrap();
                        chat.hide().unwrap();
                    }
                    popup(&surface, next);
                }
            }
        },
    );
    slint::run_event_loop()?;
    Ok(())
}
