//! Real window lifecycle regression without downloaded character assets.
//! Run on a graphical desktop: cargo run --example window_smoke --locked

#[path = "../src/role.rs"]
#[allow(dead_code)]
mod role;

#[cfg(target_os = "linux")]
#[path = "../src/hyprland.rs"]
#[allow(dead_code)]
mod hyprland;

#[cfg(target_os = "linux")]
#[path = "../src/wayland.rs"]
#[allow(dead_code)]
mod wayland;

use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_assets::ModelCache;
use pet_config::{Config, ModelEntry, Paths, PetMode};
use winit::application::ApplicationHandler;
use winit::event::WindowEvent;
use winit::event_loop::{ActiveEventLoop, ControlFlow, EventLoop};
use winit::window::WindowId;

#[derive(Debug)]
enum Stage {
    Startup,
    TrayRestored,
    #[cfg(target_os = "macos")]
    Occluded,
    #[cfg(target_os = "macos")]
    Unoccluded,
    HiddenStartup,
    SettingsRestored,
}

struct Probe {
    paths: Paths,
    cache: ModelCache,
    config: Config,
    entry: ModelEntry,
    role: Option<role::Role>,
    stage: Stage,
    stage_started: Instant,
    baseline: u64,
    completed: bool,
}

fn assert_hidden(role: &mut role::Role) {
    assert_eq!(role.window.is_visible(), Some(false));
    let frames = role.renderer.frames();
    for _ in 0..pet_render::FAILURE_FUSE + 2 {
        assert!(!role.render());
    }
    assert_eq!(role.renderer.frames(), frames);
    assert!(!role.renderer.is_fused());
}

fn check_pixel_frame(role: &mut role::Role) {
    let (width, height) = role.size();
    assert_eq!(role.renderer.render_size(), (width, height));
    // A second, solid magenta frame must never bleed into the current one.
    for scale in [1.0, 0.75, 1.15] {
        role.set_music_scale(scale);
        let rgba = role
            .renderer
            .capture_rgba(&role.model_gpu, width, height)
            .unwrap();
        for (i, px) in rgba.chunks(4).enumerate() {
            let cursor = ((i as u32 % width) as f32, (i as u32 / width) as f32);
            let opaque = role.hit_test(cursor, 8, 0);
            assert_eq!(
                px,
                if opaque { [40, 180, 220, 255] } else { [0; 4] },
                "cursor {cursor:?}, scale {scale}"
            );
        }
        assert!(!role.hit_test((0., 0.), 0, 0));
        let center = (width as f32 / 2., height as f32 / 2.);
        assert!(role.hit_test(center, 254, 0));
        assert!(!role.hit_test(center, 255, 0));
    }
    role.set_music_scale(1.);
    let center = (width as f32 / 2., height as f32 / 2.);
    let config = Config::default();
    assert!(!role.on_left_press((0., 0.), &config, 10));
    assert!(role.on_left_press(center, &config, 11));
    assert_eq!(role.on_left_release(), (false, (0., 0.)));
    #[cfg(windows)]
    {
        // Exercise the actual HWND and the same press, threshold, movement
        // and release path as winit. Supply deterministic pointer samples
        // instead of moving the user's desktop cursor.
        let config = Config {
            drag_locked: false,
            ..config
        };
        let (x, y, ..) = role.window_rect().unwrap();
        assert!(role.on_left_press(center, &config, 12));
        let (sx, sy) = role.active_drag().unwrap().press_cursor_global;
        assert!(!role.sample_drag((sx + 2., sy + 2.)));
        assert!(role.sample_drag((sx + 11., sy + 7.)));
        assert!(!role.sample_drag((sx + 11., sy + 7.)));
        let (left, top, ..) = role.window_rect().unwrap();
        assert_eq!((left, top), (x + 11, y + 7));
        assert_eq!(role.on_left_release(), (true, (11., 7.)));
        assert!(!role.sample_drag((sx + 20., sy + 20.)));
        role.set_position(x, y);
    }
    assert!(role.model.play_motion("waving"));
    role.advance_model(0.);
    assert!(role.hit_test((0., 0.), 8, 0));
    assert_eq!(
        &role
            .renderer
            .capture_rgba(&role.model_gpu, width, height)
            .unwrap()[..4],
        &[255, 0, 255, 255]
    );
}

impl Probe {
    fn transition(&mut self, stage: Stage) {
        self.stage = stage;
        self.stage_started = Instant::now();
        self.baseline = self.role.as_ref().unwrap().renderer.frames();
    }

    fn create_hidden_role(&mut self, event_loop: &ActiveEventLoop) {
        let mut previous = self.role.take().unwrap();
        let gpu = Arc::clone(previous.renderer.gpu());
        if self.entry.pet_mode == PetMode::Pixel {
            assert!(previous.model.play_motion("waving"));
            let retired = Arc::downgrade(&previous.textures);
            previous
                .swap_model(&self.entry, &self.cache, &self.config)
                .unwrap();
            assert!(retired.upgrade().is_none());
            assert!(previous.model.textures().is_empty());
            let pet_live2d::ModelHandle::Sprite(current) = &previous.model else {
                panic!("expected replacement sprite");
            };
            assert_eq!(current.player.active(), "idle");
            assert!(!current.player.triggered());
        }
        let retired = Arc::downgrade(&previous.textures);
        drop(previous);
        assert!(retired.upgrade().is_none());
        self.config.hide_live2d_model = true;
        let mut role = role::Role::create(
            event_loop,
            &self.entry,
            &self.config,
            &self.paths,
            &self.cache,
            Some(gpu),
        )
        .unwrap();
        assert_hidden(&mut role);
        assert_eq!(role.renderer.frames(), 0);
        self.role = Some(role);
        self.transition(Stage::HiddenStartup);
    }
}

impl ApplicationHandler for Probe {
    fn resumed(&mut self, event_loop: &ActiveEventLoop) {
        if self.role.is_none() {
            let role = role::Role::create(
                event_loop,
                &self.entry,
                &self.config,
                &self.paths,
                &self.cache,
                None,
            )
            .unwrap();
            println!("Window smoke adapter: {:?}", role.renderer.adapter_info());
            self.role = Some(role);
            self.stage_started = Instant::now();
        }
    }

    fn window_event(&mut self, _: &ActiveEventLoop, window_id: WindowId, event: WindowEvent) {
        let Some(role) = self
            .role
            .as_mut()
            .filter(|role| role.window.id() == window_id)
        else {
            return;
        };
        match event {
            WindowEvent::RedrawRequested => {
                role.render();
            }
            WindowEvent::Resized(size) => role.renderer.resize(size, role.window.scale_factor()),
            _ => {}
        }
    }

    fn about_to_wait(&mut self, event_loop: &ActiveEventLoop) {
        if self.completed {
            event_loop.exit();
            return;
        }
        assert!(
            self.stage_started.elapsed() < Duration::from_secs(15),
            "window smoke timed out in {:?}",
            self.stage
        );
        let role = self.role.as_mut().unwrap();
        role.advance_model(1.0 / 60.0);
        assert!(
            !role.renderer.is_fused(),
            "renderer fused in {:?}",
            self.stage
        );
        let presented = role.renderer.frames() >= self.baseline + 3
            && self.stage_started.elapsed() >= Duration::from_millis(100);
        match self.stage {
            Stage::Startup if presented => {
                assert_eq!(role.window.is_visible(), Some(true));
                if self.entry.pet_mode == PetMode::Pixel {
                    check_pixel_frame(role);
                }
                role.set_hidden(true);
                assert_hidden(role);
                role.set_hidden(false);
                self.transition(Stage::TrayRestored);
            }
            Stage::TrayRestored if presented => {
                assert_eq!(role.window.is_visible(), Some(true));
                #[cfg(target_os = "macos")]
                {
                    // Bypass Role's hide guard to exercise Metal while the
                    // window is ordered out, beyond the failure fuse threshold.
                    pet_window::macos::set_visible(&role.window, false);
                    self.transition(Stage::Occluded);
                }
                #[cfg(not(target_os = "macos"))]
                self.create_hidden_role(event_loop);
            }
            #[cfg(target_os = "macos")]
            Stage::Occluded if self.stage_started.elapsed() >= Duration::from_millis(300) => {
                // Metal may still return drawables for an ordered-out window,
                // particularly on virtual displays. Both a presented frame
                // and a temporary occlusion are valid here.
                for _ in 0..pet_render::FAILURE_FUSE + 2 {
                    role.renderer.render(&role.model_gpu).unwrap();
                }
                assert!(!role.renderer.is_fused());
                pet_window::macos::set_visible(&role.window, true);
                self.transition(Stage::Unoccluded);
            }
            #[cfg(target_os = "macos")]
            Stage::Unoccluded if presented => self.create_hidden_role(event_loop),
            Stage::HiddenStartup if self.stage_started.elapsed() >= Duration::from_millis(100) => {
                assert_hidden(role);
                assert_eq!(role.renderer.frames(), 0);
                self.config.hide_live2d_model = false;
                role.apply_display_settings(&self.config);
                self.transition(Stage::SettingsRestored);
            }
            Stage::SettingsRestored if presented => {
                assert_eq!(role.window.is_visible(), Some(true));
                self.config.hide_live2d_model = true;
                role.apply_display_settings(&self.config);
                assert_hidden(role);
                self.completed = true;
                event_loop.exit();
                return;
            }
            _ => {}
        }
        self.role.as_mut().unwrap().request_redraw();
        event_loop.set_control_flow(ControlFlow::WaitUntil(
            Instant::now() + Duration::from_millis(10),
        ));
    }
}

fn main() {
    // Some window backends catch callback panics at their FFI boundary. A smoke
    // assertion must fail the process even if the event loop would recover.
    let panic_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |panic| {
        panic_hook(panic);
        std::process::exit(1);
    }));
    let directory = tempfile::tempdir().unwrap();
    let sprite = directory.path().join("probe.webp");
    image::RgbaImage::from_fn(128, 256, |x, y| {
        if y >= 128 {
            return image::Rgba([255, 0, 255, 255]);
        }
        image::Rgba([40, 180, 220, if x > 16 && y > 16 { 255 } else { 0 }])
    })
    .save(&sprite)
    .unwrap();
    std::fs::write(
        directory.path().join("frames.json"),
        r#"{"spriteSheet":{"totalCols":1,"totalRows":2},"animations":{"idle":{"frames":1,"row":0,"loop":true},"waving":{"frames":1,"row":1,"loop":false}}}"#,
    )
    .unwrap();
    let mut entry = ModelEntry {
        character: "window-smoke".into(),
        costume: "generated-sprite".into(),
        pet_mode: PetMode::Pixel,
        ..Default::default()
    };
    entry
        .extras
        .insert("pixel_path".into(), serde_json::json!(sprite));
    // An optional avatar path exercises the same real window lifecycle with VRM.
    if let Some(path) = std::env::args().nth(1) {
        entry.path = std::fs::canonicalize(path)
            .unwrap()
            .to_string_lossy()
            .into_owned();
        entry.format = pet_config::ModelFormat::from_path(&entry.path);
        entry.pet_mode = PetMode::Live2d;
    }
    let mut probe = Probe {
        paths: Paths::with_root(directory.path()),
        cache: ModelCache::new(
            directory.path().join("cache"),
            directory.path().join("models"),
        ),
        config: Config {
            vsync: false,
            live2d_quality: pet_config::Live2dQuality::Ultra,
            ..Default::default()
        },
        entry,
        role: None,
        stage: Stage::Startup,
        stage_started: Instant::now(),
        baseline: 0,
        completed: false,
    };
    let mut builder = EventLoop::builder();
    #[cfg(target_os = "macos")]
    {
        use winit::platform::macos::{ActivationPolicy, EventLoopBuilderExtMacOS};
        builder.with_activation_policy(ActivationPolicy::Accessory);
    }
    #[cfg(target_os = "linux")]
    {
        use winit::platform::x11::EventLoopBuilderExtX11;
        builder.with_x11();
    }
    builder.build().unwrap().run_app(&mut probe).unwrap();
    assert!(probe.completed);
    println!("Window startup, hide/show and rendering recovery passed");
}
