//! One desktop-pet role: window, renderer, model, behavior, input.

use std::path::Path;
use std::sync::Arc;
use std::time::Instant;

use pet_assets::ModelCache;
use pet_behavior::{BehaviorContext, Command, RoleBehavior, RoleBehaviorConfig, WindowMotionKind};
use pet_config::{Config, Live2dQuality, ModelEntry, Placement};
use pet_input::hit::{cursor_to_model, hit_test_meshes, AlphaTexture, HitStability, HoverState};

use pet_live2d::{ModelHandle, ModelInfo};
use pet_render::{ModelGpu, RenderError, SceneRenderer};
use pet_window::placement;
use pet_window::sizing::{
    content_size, upper_body_bounds, ModelLayout, TRACK_REFERENCE_WINDOW_HEIGHT,
    TRACK_REFERENCE_WINDOW_WIDTH,
};
#[cfg(windows)]
use pet_window::win32;
use tracing::{error, info, warn};
use winit::dpi::{PhysicalPosition, PhysicalSize};
use winit::event::{ElementState, MouseButton};
use winit::event_loop::ActiveEventLoop;
#[cfg(windows)]
use winit::platform::windows::{WindowAttributesExtWindows, WindowExtWindows};
use winit::window::{Window, WindowLevel};

/// Result alias for role construction.
pub type RoleResult<T> = Result<T, RoleError>;

/// Errors raised while building a role window.
#[derive(Debug, thiserror::Error)]
pub enum RoleError {
    /// Model extraction failed.
    #[error("model cache error: {0}")]
    Cache(#[from] pet_assets::CacheError),
    /// Neocari could not load the model.
    #[error("model load error: {0}")]
    Model(#[from] pet_live2d::Live2dError),
    /// Window creation failed.
    #[error("window error: {0}")]
    Window(String),
    /// Rendering could not start.
    #[error("render error: {0}")]
    Render(#[from] RenderError),
    /// The model had no drawable geometry.
    #[error("model has no drawable bounds")]
    NoBounds,
}

pub(crate) struct DragState {
    /// Global (screen) cursor position when the drag started.
    pub press_cursor_global: (f32, f32),
    /// Window position when the drag started.
    press_window: (i32, i32),
    pub press_scale: f64,
    moved: bool,
    pub total: (f32, f32),
}

impl DragState {
    fn advance(&mut self, global: (f32, f32), scale: f64) -> Option<(i32, i32)> {
        // AppKit and Wayland report coordinates in the current window's
        // backing scale. Keep the gesture in its press-time units, including
        // when the window crosses a screen origin with a different scale.
        let ratio = scale / self.press_scale;
        let dx = (f64::from(global.0) / ratio) as f32 - self.press_cursor_global.0;
        let dy = (f64::from(global.1) / ratio) as f32 - self.press_cursor_global.1;
        if self.total == (dx, dy) || !dx.is_finite() || !dy.is_finite() {
            return None;
        }
        self.total = (dx, dy);
        self.moved |= dx * dx + dy * dy >= 16.0;
        self.moved.then(|| {
            let x = self.press_window.0.saturating_add(dx.round() as i32);
            let y = self.press_window.1.saturating_add(dy.round() as i32);
            (
                (f64::from(x) * ratio).round() as i32,
                (f64::from(y) * ratio).round() as i32,
            )
        })
    }
}

/// Coalesce animation ticks while presentation is paused. The CPU model and
/// hit geometry still advance every tick. A screenshot is also a GPU consumer.
#[derive(Default)]
struct PendingUpload {
    geometry: bool,
    matrix: bool,
}

impl PendingUpload {
    fn flush<'a>(
        &mut self,
        renderer: &SceneRenderer,
        model_gpu: &'a mut ModelGpu,
        model: &ModelHandle,
        matrix: neocari::core::Matrix44,
    ) -> &'a ModelGpu {
        if std::mem::take(&mut self.matrix) {
            model_gpu.set_matrix(renderer.gpu(), matrix);
        }
        if std::mem::take(&mut self.geometry) {
            if let Some(vrm) = model.vrm() {
                model_gpu.update_vrm(renderer.gpu(), vrm);
            } else if let Err(error) = model_gpu.update_meshes(renderer.gpu(), model.meshes()) {
                warn!(%error, "mesh upload failed");
            }
        }
        model_gpu
    }
}

/// One role window and everything it owns.
pub struct Role {
    #[cfg(target_os = "linux")]
    pub wayland: Option<crate::wayland::Desktop>,
    music: pet_behavior::music::MusicSpring,
    music_scale: f32,
    /// The winit window.
    pub window: Arc<Window>,
    /// Swapchain + renderer for this window.
    pub renderer: SceneRenderer,
    /// Loaded model (moc or moc3).
    pub model: ModelHandle,
    /// GPU copies of meshes, textures and clipping.
    pub model_gpu: ModelGpu,
    pending_upload: PendingUpload,
    /// Behavior state machine.
    pub behavior: RoleBehavior,
    /// Model-space content bounds.
    pub bounds: pet_window::sizing::Bounds,
    /// Stable model scale and padded animation viewport.
    pub layout: ModelLayout,
    /// Fixed head-tracking reference window in physical pixels.
    pub tracking_reference: (f32, f32),
    /// Model → clip matrix.
    pub matrix: neocari::core::Matrix44,
    /// Persisted placement record.
    pub placement: Placement,
    /// Config entry this role was created from.
    pub entry: ModelEntry,
    /// Lossless original-resolution alpha channels for hit testing.
    pub textures: Arc<Vec<AlphaTexture>>,
    /// Window position before any emotion displacement.
    pub base_position: (i32, i32),
    /// Last cursor event position in local physical pixels, used for clicks.
    cursor: Option<(f32, f32)>,
    /// Active drag gesture.
    dragging: Option<DragState>,
    /// Hit stability compensation state.
    stability: HitStability,
    /// Whether click-through is currently enabled.
    pub click_through: bool,
    /// Whether the cursor rests on the model's visible pixels.
    hover: HoverState,
    /// Hover transition not yet reported to the Qt side.
    hover_change: Option<bool>,
    /// Last passthrough poll timestamp.
    last_passthrough_poll: Instant,
    /// Window hidden by the user (tray / radial menu).
    pub hidden: bool,
    /// Global display setting, independent of hiding a role via the tray/menu.
    hide_live2d_model: bool,
    /// Whether the first frame has been presented.
    first_frame_done: bool,
    /// Cached model info for the settings UI.
    info: ModelInfo,
    /// Timestamp of the last topmost re-assert.
    last_topmost: Instant,
    /// Model selection bookkeeping for `MODEL_DATA` messages.
    pub character: String,
    pub costume: String,
}

impl Role {
    pub fn music_scale(&self) -> f32 {
        self.music_scale
    }

    pub fn music_active(&self, config: &Config) -> bool {
        cfg!(windows)
            && config.music_bounce_enabled
            && !self.hidden
            && !self.hide_live2d_model
            && self.dragging.is_none()
            && !self.behavior.window_motion_active()
    }

    pub fn tick_music(&mut self, active: bool, peak: f64, dt: f64) {
        let scale = self.music.update(active, peak, dt);
        self.set_music_scale(scale);
    }

    fn reset_music(&mut self) {
        self.music.reset();
        self.set_music_scale(1.0);
    }

    /// Keep rendering and inverse hit testing on the same audio transform.
    pub fn set_music_scale(&mut self, scale: f32) {
        let scale = if self.dragging.is_some() || self.behavior.window_motion_active() {
            1.0
        } else {
            scale
        };
        let scale = if scale.is_finite() {
            scale.clamp(0.65, 1.20)
        } else {
            1.0
        };
        if self.music_scale == scale {
            return;
        }
        self.music_scale = scale;
        let base = self.layout.matrix(self.model.flips_y());
        let mut stretch = neocari::core::Matrix44::identity();
        stretch.scale(1.0, scale);
        stretch.translate(0.0, scale - 1.0);
        self.matrix = neocari::core::Matrix44::multiply_matrices(&stretch, &base);
        if let ModelHandle::Sprite(sprite) = &self.model {
            self.model_gpu.update_pixel(sprite.displayed, scale);
            return;
        }
        self.pending_upload.matrix = true;
    }
    /// Builds a role window for `entry`.
    ///
    /// `gpu` is reused when a second role is added so the process keeps a single
    /// device and queue.
    pub fn create(
        event_loop: &ActiveEventLoop,
        entry: &ModelEntry,
        config: &Config,
        paths: &pet_config::Paths,
        cache: &ModelCache,
        gpu: Option<Arc<pet_render::Gpu>>,
    ) -> RoleResult<Self> {
        let started = Instant::now();
        let mut model = if entry.pet_mode == pet_config::PetMode::Pixel {
            let path = entry
                .extras
                .get("pixel_path")
                .and_then(serde_json::Value::as_str)
                .map(std::path::PathBuf::from)
                .unwrap_or_else(|| {
                    paths
                        .root()
                        .join("pixels")
                        .join(format!("{}.webp", entry.character))
                });
            ModelHandle::load(&path)?
        } else {
            let resolved = cache.resolve(&entry.path)?;
            ModelHandle::load(&resolved.model_path)?
        };
        let info = model.info().clone();

        let bounds = content_size(model.meshes()).ok_or(RoleError::NoBounds)?;
        let layout = layout_for_model(&model, bounds, config, entry);
        let dpr = event_loop
            .primary_monitor()
            .or_else(|| event_loop.available_monitors().next())
            .map(|monitor| monitor.scale_factor())
            .unwrap_or(1.0);
        #[cfg(target_os = "linux")]
        let is_wayland =
            winit::platform::wayland::ActiveEventLoopExtWayland::is_wayland(event_loop);
        #[cfg(target_os = "linux")]
        let monitors = if is_wayland {
            crate::wayland::monitors(event_loop.available_monitors(), dpr)
        } else {
            placement::monitors_for_scale(dpr)
        };
        #[cfg(not(target_os = "linux"))]
        let monitors = placement::monitors_for_scale(dpr);
        let scale = config.effective_scale_percent();
        let tracking_reference = tracking_reference(scale, dpr);
        let (width, height) = layout.window_size(scale, dpr);
        let primary = monitors.iter().find(|monitor| monitor.is_primary).cloned();
        let mut stored = entry.active_placement().clone();
        #[cfg(target_os = "linux")]
        if is_wayland {
            stored = placement::placement_at_scale(&stored, dpr);
        }
        #[cfg(target_os = "macos")]
        {
            stored = placement::placement_at_scale(&stored, dpr);
        }
        stored.width = width;
        stored.height = height;
        let decision =
            placement::resolve_position(&stored, (width, height), &monitors, primary.as_ref());
        stored.x = decision.x;
        stored.y = decision.y;
        if let Some(monitor) = decision.monitor.as_ref() {
            let recorded =
                placement::record_placement((decision.x, decision.y, width, height), dpr, monitor);
            stored.relative_x = recorded.relative_x;
            stored.relative_y = recorded.relative_y;
            stored.right_offset = recorded.right_offset;
            stored.bottom_offset = recorded.bottom_offset;
            stored.screen_name = recorded.screen_name;
            stored.screen_serial = recorded.screen_serial;
            stored.screen_manufacturer = recorded.screen_manufacturer;
            stored.screen_model = recorded.screen_model;
            stored.screen_geometry = recorded.screen_geometry;
            stored.screen_available_geometry = recorded.screen_available_geometry;
            stored.device_pixel_ratio = recorded.device_pixel_ratio;
        }
        info!(
            character = %entry.character,
            costume = %entry.costume,
            ?decision.decision,
            x = decision.x,
            y = decision.y,
            width,
            height,
            "creating role window"
        );

        let attributes = Window::default_attributes()
            .with_title(format!("{}-{}", entry.character, entry.costume))
            .with_transparent(true)
            .with_decorations(false)
            .with_resizable(false)
            .with_window_level(WindowLevel::AlwaysOnTop)
            .with_active(false)
            .with_visible(false)
            .with_inner_size(PhysicalSize::new(width, height))
            .with_position(PhysicalPosition::new(decision.x, decision.y));
        #[cfg(windows)]
        let attributes = attributes
            .with_skip_taskbar(true)
            // DirectComposition supplies the entire visual. A redirected HWND
            // bitmap underneath it can show through as black on Windows 11.
            .with_no_redirection_bitmap(true);
        #[cfg(target_os = "linux")]
        let wayland = is_wayland.then(crate::wayland::Desktop::new);
        #[cfg(target_os = "linux")]
        let attributes = if let Some(desktop) = &wayland {
            use winit::platform::wayland::WindowAttributesExtWayland;
            attributes
                .with_name(crate::wayland::APP_ID, "bandori-pet")
                .with_inner_size(PhysicalSize::new(width, height).to_logical::<f64>(dpr))
                .with_title(desktop.title(&format!("{}-{}", entry.character, entry.costume)))
        } else {
            use winit::platform::x11::{WindowAttributesExtX11, WindowType};
            attributes
                .with_name("bandori-pet", "BANDORI-PET-LITE")
                .with_x11_window_type(vec![WindowType::Utility])
        };
        #[cfg(target_os = "macos")]
        let attributes = {
            use winit::platform::macos::WindowAttributesExtMacOS;
            attributes
                .with_has_shadow(false)
                .with_accepts_first_mouse(true)
                .with_position(winit::dpi::LogicalPosition::new(
                    decision.x as f64 / dpr,
                    decision.y as f64 / dpr,
                ))
                .with_inner_size(winit::dpi::LogicalSize::new(
                    width as f64 / dpr,
                    height as f64 / dpr,
                ))
        };
        let window = Arc::new(
            event_loop
                .create_window(attributes)
                .map_err(|error| RoleError::Window(error.to_string()))?,
        );

        #[cfg(target_os = "macos")]
        pet_window::macos::apply_overlay_style(&window);
        #[cfg(target_os = "linux")]
        pet_window::x11::apply_overlay_style(&window);

        #[cfg(windows)]
        {
            if let Some(hwnd) = win32::hwnd_of(&window) {
                win32::apply_pet_style(hwnd, config.obs_window_capture_compatible)
                    .map_err(|error| RoleError::Window(error.to_string()))?;
                win32::set_window_rect(hwnd, decision.x, decision.y, width, height);
            }
        }

        let quality = render_quality(&model, config);
        let renderer = match gpu {
            Some(gpu) => SceneRenderer::with_gpu(
                gpu,
                Arc::clone(&window),
                config.vsync,
                quality,
                config.opacity,
            )?,
            None => SceneRenderer::new(
                Arc::clone(&window),
                config.vsync,
                quality,
                config.opacity,
                config.gpu_acceleration,
            )?,
        };

        let matrix = layout.matrix(model.flips_y());
        let model_gpu = upload(&renderer, &model, matrix)?;
        if config.hide_live2d_model {
            // Static texture uploads also own staging buffers until submit.
            renderer.gpu().queue.submit([]);
        }
        if let Ok(output) = std::env::var("BANDORI_PET_SNAPSHOT") {
            let rgba = if matches!(model, ModelHandle::Sprite(_)) {
                renderer.capture_rgba(&model_gpu, width, height)?
            } else if let Some(vrm) = model.vrm() {
                pet_render::render_vrm_preview_with_quality(vrm, matrix, width, height, quality)?
            } else {
                pet_render::render_preview_with_quality(
                    model.meshes(),
                    model.textures(),
                    matrix,
                    width,
                    height,
                    quality,
                )?
            };
            image::save_buffer(output, &rgba, width, height, image::ColorType::Rgba8)
                .map_err(|error| RoleError::Window(format!("snapshot failed: {error}")))?;
        }
        let textures = Self::take_hit_textures(&mut model);

        let mut behavior = RoleBehavior::new(pet_util::Rng::from_entropy().next_u64());
        behavior.set_config(behavior_settings(config, entry));

        model.set_auto_blink(true);
        model.set_auto_breath(true);

        info!(
            ms = started.elapsed().as_millis(),
            format = ?info.format,
            motions = info.motion_groups.len(),
            expressions = info.expression_names.len(),
            "role ready"
        );

        let mut role = Self {
            #[cfg(target_os = "linux")]
            wayland,
            music: pet_behavior::music::MusicSpring::new(),
            music_scale: 1.0,
            window,
            renderer,
            model,
            model_gpu,
            pending_upload: PendingUpload::default(),
            behavior,
            bounds,
            layout,
            tracking_reference,
            matrix,
            placement: stored,
            entry: entry.clone(),
            textures,
            base_position: (decision.x, decision.y),
            cursor: None,
            dragging: None,
            stability: HitStability::default(),
            click_through: false,
            hover: HoverState::default(),
            hover_change: None,
            last_passthrough_poll: Instant::now(),
            hidden: false,
            hide_live2d_model: config.hide_live2d_model,
            first_frame_done: false,
            info,
            last_topmost: Instant::now(),
            character: entry.character.clone(),
            costume: entry.costume.clone(),
        };
        role.apply_display_settings(config);
        #[cfg(target_os = "macos")]
        role.record_placement();
        // The configured default motion/expression used to be dropped on the floor
        // here, so the pet stood in the neutral pose until the first ambient action.
        for command in role.behavior.start(0.0) {
            role.apply_command(&command);
        }
        // Start safe even if the cursor is already in a transparent corner.
        let click_through = role.should_be_click_through(config, 0);
        role.set_click_through(click_through);

        // Windows needs a frame before showing its hidden HWND. On macOS,
        // apply_display_settings has already ordered the window front: Metal
        // cannot acquire a drawable until AppKit reports it as visible.
        let presented = role.render();
        #[cfg(windows)]
        if let Some(hwnd) = win32::hwnd_of(&role.window) {
            win32::reassert_topmost(hwnd);
        }
        if !presented && !role.hide_live2d_model {
            warn!("first frame was not presented; retrying when the surface is ready");
            role.window.request_redraw();
        }
        Ok(role)
    }

    /// Model capabilities for the settings window.
    pub fn info(&self) -> &ModelInfo {
        &self.info
    }

    /// Current motion group names.
    pub fn motion_names(&self) -> &[String] {
        &self.info.motion_groups
    }

    /// Current expression names.
    pub fn expression_names(&self) -> &[String] {
        &self.info.expression_names
    }

    /// Replaces the behavior config after a settings change.
    pub fn set_behavior_config(&mut self, config: &Config) {
        self.behavior
            .set_config(behavior_settings(config, &self.entry));
    }

    /// Applies instant-level settings (fps handled by the loop, opacity/quality here).
    pub fn apply_display_settings(&mut self, config: &Config) {
        #[cfg(target_os = "linux")]
        if let Some(desktop) = &mut self.wayland {
            desktop.overlay = config.game_topmost;
        }
        self.renderer.set_show_fps(config.show_fps);
        self.renderer.set_opacity(config.opacity);
        self.renderer
            .set_quality(render_quality(&self.model, config));
        if self.renderer.vsync() != config.vsync {
            self.renderer.set_vsync(config.vsync);
        }
        self.hide_live2d_model = config.hide_live2d_model;
        if !self.music_active(config) {
            self.reset_music();
        }
        self.sync_visibility();
    }

    /// Rebuilds the window for a scale change (RebuildWindow apply level).
    pub fn apply_scale(&mut self, config: &Config, dpr: f64) -> RoleResult<()> {
        let scale = config.effective_scale_percent();
        self.layout = layout_for_model(&self.model, self.bounds, config, &self.entry);
        // Layout may change even when the window size is unchanged (MOC3 crop).
        let music_scale = self.music_scale;
        self.music_scale = f32::NAN;
        self.set_music_scale(music_scale);
        self.tracking_reference = tracking_reference(scale, dpr);
        let (width, height) = self.layout.window_size(scale, dpr);
        let (x, y, current_width, current_height) = self.window_rect().unwrap_or((
            self.base_position.0,
            self.base_position.1,
            self.window.inner_size().width,
            self.window.inner_size().height,
        ));
        if current_width == width && current_height == height {
            return Ok(());
        }
        // Keep the bottom-right corner anchored so the pet does not jump off-screen.
        let new_x = x + (current_width as i32 - width as i32);
        let new_y = y + (current_height as i32 - height as i32);
        self.request_size(width, height);
        self.base_position = (new_x, new_y);
        self.set_position(new_x, new_y);
        self.renderer.resize(PhysicalSize::new(width, height), dpr);
        self.record_placement();
        Ok(())
    }

    fn request_size(&self, width: u32, height: u32) {
        let size = PhysicalSize::new(width, height);
        #[cfg(target_os = "linux")]
        if self.wayland.is_some() {
            self.window.set_min_inner_size(Some(size));
            self.window.set_max_inner_size(Some(size));
        }
        let _ = self.window.request_inner_size(size);
    }

    /// Window rect `(x, y, width, height)` in physical pixels.
    pub fn window_rect(&self) -> Option<(i32, i32, u32, u32)> {
        #[cfg(target_os = "linux")]
        if let Some(desktop) = &self.wayland {
            let (x, y) = desktop.origin(self.window.scale_factor())?;
            let size = self.window.inner_size();
            return Some((x, y, size.width, size.height));
        }
        #[cfg(windows)]
        if let Some(hwnd) = win32::hwnd_of(&self.window) {
            return win32::window_rect(hwnd);
        }
        #[cfg(not(windows))]
        {
            let position = self.window.outer_position().ok()?;
            let size = self.window.inner_size();
            Some((position.x, position.y, size.width, size.height))
        }
        #[cfg(windows)]
        None
    }

    /// Moves the window without activating it.
    pub fn set_position(&mut self, x: i32, y: i32) {
        #[cfg(target_os = "linux")]
        if let Some(desktop) = &mut self.wayland {
            desktop.set_position(x, y, self.window.scale_factor());
            return;
        }
        #[cfg(windows)]
        if let Some(hwnd) = win32::hwnd_of(&self.window) {
            let (_, _, width, height) = self.window_rect().unwrap_or((
                x,
                y,
                self.window.inner_size().width,
                self.window.inner_size().height,
            ));
            win32::set_window_rect(hwnd, x, y, width, height);
            return;
        }
        self.window.set_outer_position(PhysicalPosition::new(x, y));
    }

    fn monitors(&self) -> Vec<placement::MonitorInfo> {
        #[cfg(target_os = "linux")]
        if let Some(desktop) = &self.wayland {
            return desktop.monitors(self.window.scale_factor());
        }
        placement::monitors_for_scale(self.window.scale_factor())
    }

    #[cfg(target_os = "linux")]
    pub fn poll_wayland(&mut self, config: &Config, index: usize) {
        let track = config.wayland_hyprland_global_pointer_allowed
            && config.live2d_head_tracking_enabled
            && self.presented()
            && !matches!(self.model, ModelHandle::Sprite(_));
        let Some(desktop) = &mut self.wayland else {
            return;
        };
        let dpr = self.window.scale_factor();
        desktop.hyprland.poll(track, self.cursor, dpr);
        if !desktop.poll() {
            return;
        }
        let saved = placement::placement_at_scale(self.entry.active_placement(), dpr);
        let _ = self.apply_scale(config, dpr);
        let size = self
            .layout
            .window_size(config.effective_scale_percent(), dpr);
        let outputs = self.monitors();
        let initial = placement::resolve_position(&saved, size, &outputs, outputs.first());
        let offset = if saved.is_unset() {
            36 * index as i32
        } else {
            0
        };
        self.base_position = (initial.x - offset, initial.y - offset);
        self.set_position(self.base_position.0, self.base_position.1);
        self.record_placement();
    }

    /// Records the current window rect into the placement record.
    pub fn record_placement(&mut self) {
        let Some((x, y, width, height)) = self.window_rect() else {
            return;
        };
        let monitors = self.monitors();
        let monitor =
            placement::monitor_at(&monitors, (x + width as i32 / 2, y + height as i32 / 2));
        let Some(monitor) = monitor else {
            return;
        };
        let recorded = placement::record_placement(
            (x, y, width, height),
            self.window.scale_factor(),
            &monitor,
        );
        self.placement = recorded;
        self.entry.record_position(self.placement.clone());
        self.base_position = (x, y);
    }

    /// Places a new/reset role in a free part of the current monitor.
    pub fn place_apart(&mut self, occupied: &[(i32, i32, u32, u32)]) {
        let Some((x, y, width, height)) = self.window_rect() else {
            return;
        };
        let monitors = self.monitors();
        if let Some(monitor) =
            placement::monitor_at(&monitors, (x + width as i32 / 2, y + height as i32 / 2))
        {
            let (x, y) =
                placement::unoccupied_position((x, y), (width, height), monitor.work, occupied);
            self.set_position(x, y);
            self.base_position = (x, y);
        }
    }

    /// Advances the CPU model by `dt` independently of presentation.
    pub fn advance_model(&mut self, dt: f32) {
        if let ModelHandle::Sprite(sprite) = &mut self.model {
            if !self.hidden && !self.hide_live2d_model {
                sprite.update(dt);
                self.model_gpu
                    .update_pixel(sprite.displayed, self.music_scale);
            }
            return;
        }
        if matches!(self.model, ModelHandle::Vrm(_)) {
            if let (Some((x, y, width, _)), Some(vrm)) = (self.window_rect(), self.model.vrm_mut())
            {
                let units_per_pixel = self.layout.viewport.width() / width.max(1) as f32;
                vrm.set_desktop_position(x, y, units_per_pixel);
            }
        }
        if !self.model.update(dt) {
            warn!("model update failed");
            return;
        }
        self.pending_upload.geometry = true;
    }

    pub fn capture_rgba(&mut self, width: u32, height: u32) -> Result<Vec<u8>, RenderError> {
        let model = self.pending_upload.flush(
            &self.renderer,
            &mut self.model_gpu,
            &self.model,
            self.matrix,
        );
        self.renderer.capture_rgba(model, width, height)
    }

    /// Schedules a frame, retrying startup directly while a hidden window may
    /// not yet receive redraw events (including an initially hidden role).
    pub fn request_redraw(&mut self) {
        if self.hidden || self.hide_live2d_model {
            #[cfg(target_os = "linux")]
            if self
                .wayland
                .as_ref()
                .is_some_and(|desktop| !desktop.cleared)
            {
                self.render();
            }
            return;
        }
        if !self.first_frame_done {
            self.render();
        }
        self.window.request_redraw();
    }

    /// Renders one frame.
    pub fn render(&mut self) -> bool {
        #[cfg(target_os = "linux")]
        if let Some(desktop) = &mut self.wayland {
            if self.hidden || self.hide_live2d_model {
                if !desktop.cleared && !self.renderer.is_fused() {
                    desktop.cleared = self.renderer.clear_surface().unwrap_or(false);
                }
                return false;
            }
            desktop.cleared = false;
        }
        if self.hidden || self.hide_live2d_model || self.renderer.is_fused() {
            return false;
        }
        match self.renderer.render_with_upload(|renderer| {
            self.pending_upload
                .flush(renderer, &mut self.model_gpu, &self.model, self.matrix)
        }) {
            Ok(true) => {
                if !self.first_frame_done {
                    self.first_frame_done = true;
                    self.sync_visibility();
                }
                true
            }
            Ok(false) => false,
            Err(error) => {
                error!(%error, "render failed");
                false
            }
        }
    }

    /// Cursor position in local physical pixels.
    pub fn cursor_local(&self) -> Option<(f32, f32)> {
        self.cursor
    }

    /// Anchor the radial menu to the hit-tested button release. A later
    /// global cursor query can already be on a different monitor.
    pub fn context_menu_position(&self, click: (f32, f32)) -> Option<serde_json::Value> {
        let position = self
            .window_rect()
            .map(|(x, y, _, _)| (x as f32 + click.0, y as f32 + click.1))
            .or_else(|| self.desktop_cursor());
        #[cfg(target_os = "linux")]
        if self.wayland.is_some() {
            let scale = self.window.scale_factor();
            if let Some((x, y)) = position {
                return Some(serde_json::json!({"x": f64::from(x)/scale, "y": f64::from(y)/scale}));
            }
            return Some(serde_json::json!({"coordinate_space": "output_center",
                "screen_name": self.window.current_monitor().and_then(|m| m.name())}));
        }
        let (x, y) = position?;
        #[cfg(target_os = "macos")]
        {
            // AppKit positions use desktop points. The undecorated window's
            // native origin and hit-tested point use backing pixels.
            let scale = self.window.scale_factor();
            Some(serde_json::json!({"x": x as f64 / scale, "y": y as f64 / scale}))
        }
        #[cfg(not(target_os = "macos"))]
        {
            let monitors = self.monitors();
            let mut position =
                serde_json::json!({"x":x, "y":y, "coordinate_space":"native_physical"});
            if let Some(monitor) = placement::monitor_at(&monitors, (x as i32, y as i32)) {
                position["screen_name"] = serde_json::json!(monitor.name);
                position["screen_geometry"] = serde_json::json!(monitor.geometry);
            }
            Some(position)
        }
    }

    /// Resolve click commands against the current model before applying them.
    pub fn on_click(&mut self, region: pet_config::ClickRegion, now: f64) {
        for command in self.behavior.on_model_click(
            region,
            now,
            &self.info.motion_groups,
            &self.info.expression_names,
            &self.character,
        ) {
            self.apply_command(&command);
        }
    }

    /// Applies a command produced outside `tick` (click feedback).
    pub fn apply_external_command(&mut self, command: &Command) {
        self.apply_command(command);
    }

    /// Passthrough duty cycle: 16 ms while the cursor is near, 125 ms when idle.
    pub fn poll_passthrough(&mut self, config: &Config, now_ms: u64) {
        // A click-through window receives no CursorMoved/Entered events. Use the
        // global cursor so it can become interactive again without a 125ms lag.
        let near = self.desktop_cursor().zip(self.window_rect()).is_some_and(
            |((cx, cy), (x, y, width, height))| {
                cx >= x as f32 - 96.0
                    && cy >= y as f32 - 96.0
                    && cx < x as f32 + width as f32 + 96.0
                    && cy < y as f32 + height as f32 + 96.0
            },
        );
        let interval = if near { 16 } else { 125 };
        if self.last_passthrough_poll.elapsed().as_millis() < interval as u128 {
            return;
        }
        self.last_passthrough_poll = Instant::now();
        let (should, over_model) = self.passthrough_state(config, now_ms);
        self.set_click_through(should);
        if let Some(inside) = self.hover.update(over_model) {
            self.hover_change = Some(inside);
        }
    }

    /// Takes the hover transition since the last call, if any.
    pub fn take_hover_change(&mut self) -> Option<bool> {
        self.hover_change.take()
    }

    /// Updates the cached cursor position; `None` when the cursor left the window.
    pub fn set_cursor(&mut self, position: Option<(f32, f32)>) {
        self.cursor = position;
    }

    /// Tests a local physical-pixel cursor position against the model.
    pub fn hit_test(&mut self, cursor: (f32, f32), alpha_threshold: u8, now_ms: u64) -> bool {
        let size = self.window.inner_size();
        if let ModelHandle::Sprite(sprite) = &self.model {
            return sprite
                .displayed
                .texel(cursor, self.size(), self.music_scale)
                .is_some_and(|(x, y)| self.textures[0].texel_alpha(x, y) > alpha_threshold);
        }
        let result = hit_test_meshes(
            self.model.meshes(),
            &self.textures,
            self.matrix,
            cursor,
            (size.width, size.height),
            alpha_threshold,
        );
        self.stability.confirm(result.hit, cursor, now_ms)
    }

    /// Region for a local cursor position.
    ///
    /// The 7-region split uses content bounds, excluding transparent padding.
    pub fn region_at(&mut self, cursor: (f32, f32)) -> pet_config::ClickRegion {
        let size = self.window.inner_size();
        let Some(point) = cursor_to_model(self.matrix, cursor, (size.width, size.height)) else {
            return pet_config::ClickRegion::UpperBodyCenter;
        };
        let area = self
            .model
            .hit_test_area(point.0, point.1)
            .unwrap_or_default();
        let x_ratio = ((point.0 - self.bounds.min_x) / self.bounds.width()).clamp(0.0, 1.0);
        let model_y_ratio = (point.1 - self.bounds.min_y) / self.bounds.height();
        let y_ratio = if self.model.flips_y() {
            model_y_ratio
        } else {
            1.0 - model_y_ratio
        }
        .clamp(0.0, 1.0);
        let region = pet_input::classify_region(x_ratio, y_ratio, &area);
        tracing::debug!(
            region = region.key(),
            x_ratio = format_args!("{x_ratio:.2}"),
            y_ratio = format_args!("{y_ratio:.2}"),
            area = area.as_str(),
            "click region"
        );
        region
    }

    /// Handles a left-button press.
    pub fn on_left_press(&mut self, cursor: (f32, f32), config: &Config, now_ms: u64) -> bool {
        let hit = self.hit_test(cursor, config.live2d_hit_alpha_threshold, now_ms);
        if !hit || config.drag_locked {
            return hit;
        }
        let Some((x, y, ..)) = self.window_rect() else {
            #[cfg(target_os = "linux")]
            if let Some(desktop) = self.wayland.as_mut() {
                // After moving, wait for another surface-local cursor event.
                desktop
                    .hyprland
                    .poll(false, None, self.window.scale_factor());
                let _ = self.window.drag_window();
            }
            return hit;
        };
        // Drag math uses the *global* cursor: moving the window changes the local
        // cursor by the same amount, which would otherwise create a feedback loop
        // that makes the window lag behind the pointer.
        let press_cursor_global = self
            .desktop_cursor()
            .unwrap_or((x as f32 + cursor.0, y as f32 + cursor.1));
        self.dragging = Some(DragState {
            press_cursor_global,
            press_window: (x, y),
            press_scale: self.desktop_scale(),
            moved: false,
            total: (0.0, 0.0),
        });
        self.reset_music();
        true
    }

    /// Handles cursor movement while dragging; returns whether the window moved.
    pub fn on_cursor_moved_drag(&mut self) -> bool {
        if self.dragging.is_none() {
            return false;
        }
        let Some(global) = self.desktop_cursor() else {
            return false;
        };
        self.sample_drag(global)
    }

    pub fn active_drag(&self) -> Option<&DragState> {
        self.dragging.as_ref()
    }

    /// Use the same physical sample for the window and the outgoing gesture.
    pub fn sample_drag(&mut self, global: (f32, f32)) -> bool {
        let scale = self.desktop_scale();
        let Some((x, y)) = self
            .dragging
            .as_mut()
            .and_then(|d| d.advance(global, scale))
        else {
            return false;
        };
        self.set_position(x, y);
        true
    }

    /// Finishes a drag; returns `(moved, total_delta)`.
    pub fn on_left_release(&mut self) -> (bool, (f32, f32)) {
        match self.dragging.take() {
            Some(drag) => {
                if drag.moved {
                    self.record_placement();
                }
                (drag.moved, drag.total)
            }
            None => (false, (0.0, 0.0)),
        }
    }

    fn tick_pixel(&mut self, dt: f32) {
        let rect = self.window_rect();
        let ModelHandle::Sprite(sprite) = &mut self.model else {
            return;
        };
        if self.hidden
            || self.hide_live2d_model
            || self.dragging.is_some()
            || self.behavior.window_motion_active()
            || sprite.player.triggered()
        {
            sprite.wander.reset();
            return;
        }
        let hover = self.hover.inside();
        if hover || self.behavior.config().drag_locked || rect.is_none() {
            sprite.wander.reset();
            sprite
                .player
                .ambient(if hover { "waiting" } else { "idle" });
            return;
        }
        let rect = rect.unwrap();
        let (next, animation) = sprite.wander.step(dt, rect, self.placement.work_area());
        sprite.player.ambient(animation);
        if next != (rect.0, rect.1) {
            self.base_position = next;
            self.set_position(next.0, next.1);
        }
    }

    /// Runs one behavior tick and applies its commands.
    pub fn tick_behavior(
        &mut self,
        now: f64,
        dt: f32,
        idle_seconds: f64,
        peer_center: Option<(f32, f32)>,
        own_center: (f32, f32),
    ) -> Vec<Command> {
        let size = self.window.inner_size();
        if matches!(self.model, ModelHandle::Sprite(_)) {
            self.tick_pixel(dt);
            if !self.behavior.window_motion_active() {
                return Vec::new();
            }
        }
        let hour = pet_util::time_of_day::local_hour();
        // Window events stop outside the window and while it is click-through.
        // Sample the screen cursor every tick, keeping out-of-bounds local
        // coordinates so head tracking still sees targets beyond the window.
        let cursor_local = self
            .desktop_cursor()
            .zip(self.window_rect())
            .map(|((cx, cy), (x, y, ..))| (cx - x as f32, cy - y as f32))
            .or(self.cursor);
        #[cfg(target_os = "linux")]
        let cursor_local = cursor_local.or_else(|| {
            self.wayland
                .as_ref()?
                .hyprland
                .cursor(self.window.scale_factor())
        });
        let context = BehaviorContext {
            now,
            dt,
            cursor_local,
            surface: (size.width, size.height),
            idle_seconds,
            hour,
            peer_center,
            own_center,
            screen: self.screen_bounds(),
            tracking_reference: self.tracking_reference,
            motion_names: &self.info.motion_groups,
            expression_names: &self.info.expression_names,
            character: &self.character,
            motion_finished: self.model.is_motion_finished(),
        };
        let commands = self.behavior.tick(&context, self.base_position);
        for command in &commands {
            self.apply_command(command);
        }
        commands
    }

    fn apply_command(&mut self, command: &Command) {
        match command {
            Command::PlayMotion(group) | Command::PlayRestMotion(group) => {
                tracing::debug!(motion = %group, "play motion");
                let group = if group.is_empty() {
                    self.info.default_motion_group()
                } else {
                    Some(group.as_str())
                };
                let Some(group) = group else { return };
                let played = if matches!(command, Command::PlayRestMotion(_)) {
                    self.model.play_rest_motion(group)
                } else {
                    self.model.play_motion(group)
                };
                if !played {
                    warn!(group, "motion not available on this model");
                }
            }
            Command::PlayExpression(name) => {
                tracing::debug!(expression = %name, "play expression");
                if name.is_empty() {
                    // Bandori models name their expressions after the emotion
                    // (`smile01`, …) and ship no expression called `default`, so a
                    // revert has to fade the active one out instead of looking up
                    // a name that does not exist.
                    self.model.clear_expression();
                } else if !self.model.play_expression(name) {
                    warn!(name, "expression not available on this model");
                }
            }
            Command::PlayRandomMotion => {
                self.play_random_motion();
            }
            Command::SetDrag(x, y) => {
                tracing::trace!(x, y, "model gaze target");
                self.model.set_drag(*x, *y);
            }
            Command::MoveWindow(x, y) => {
                if !self.dragging.as_ref().is_some_and(|drag| drag.moved) {
                    self.set_position(*x, *y);
                }
            }
        }
    }

    /// Should the window be click-through right now?
    pub fn should_be_click_through(&mut self, config: &Config, now_ms: u64) -> bool {
        self.passthrough_state(config, now_ms).0
    }

    /// Returns (click-through, cursor over the model). A drag never counts as
    /// hovering, and without a global cursor the window-level cursor stands in.
    fn passthrough_state(&mut self, config: &Config, now_ms: u64) -> (bool, bool) {
        if self.dragging.is_some() {
            return (false, false);
        }
        if self.hide_live2d_model || self.hidden || config.opacity <= 0.0 {
            return (true, false);
        }
        let Some(global) = self.desktop_cursor() else {
            return (false, self.cursor.is_some());
        };
        let Some((x, y, width, height)) = self.window_rect() else {
            return (false, false);
        };
        let outside = global.0 < x as f32
            || global.1 < y as f32
            || global.0 >= x as f32 + width as f32
            || global.1 >= y as f32 + height as f32;
        if outside {
            self.stability.reset();
            return (true, false);
        }
        let local = (global.0 - x as f32, global.1 - y as f32);
        let size = self.window.inner_size();
        if matches!(self.model, ModelHandle::Sprite(_)) {
            let hit = self.hit_test(local, config.live2d_hit_alpha_threshold, now_ms);
            let hover = self.stability.confirm_with(hit, local, now_ms, 80);
            return (!hit, hover);
        }
        let raw_hit = hit_test_meshes(
            self.model.meshes(),
            &self.textures,
            self.matrix,
            local,
            (size.width, size.height),
            config.live2d_hit_alpha_threshold,
        )
        .hit;
        let hit = self.stability.confirm_with(raw_hit, local, now_ms, 80);
        (!hit, hit)
    }

    /// Sets click-through if the state changed.
    pub fn set_click_through(&mut self, enabled: bool) {
        if self.click_through == enabled {
            return;
        }
        // Keep winit's cached IGNORE_CURSOR_EVENT flag in sync with EXSTYLE.
        // Raw SetWindowLongPtrW changes disappear on its next flag update.
        match self.window.set_cursor_hittest(!enabled) {
            Ok(()) => self.click_through = enabled,
            Err(error) => warn!(%error, "could not change cursor hit testing"),
        }
    }

    /// Re-asserts topmost z-order (game compatibility guard).
    pub fn guard_topmost(&mut self, enabled: bool) {
        if !enabled {
            return;
        }
        if self.last_topmost.elapsed().as_millis() < 1000 {
            return;
        }
        self.last_topmost = Instant::now();
        #[cfg(not(windows))]
        self.window.set_window_level(WindowLevel::AlwaysOnTop);
        #[cfg(windows)]
        if let Some(hwnd) = win32::hwnd_of(&self.window) {
            win32::reassert_topmost(hwnd);
        }
    }

    /// Window center in screen coordinates.
    pub fn center(&self) -> (f32, f32) {
        match self.window_rect() {
            Some((x, y, width, height)) => (
                x as f32 + width as f32 * 0.5,
                y as f32 + height as f32 * 0.5,
            ),
            None => (0.0, 0.0),
        }
    }

    /// Current monitor bounds in physical pixels: `(left, top, right, bottom)`.
    pub fn screen_bounds(&self) -> (f32, f32, f32, f32) {
        #[cfg(target_os = "linux")]
        if let Some(bounds) = self
            .wayland
            .as_ref()
            .and_then(|desktop| desktop.screen_bounds(self.center(), self.window.scale_factor()))
        {
            return bounds;
        }
        let monitor = self
            .window
            .current_monitor()
            .or_else(|| self.window.available_monitors().next());
        match monitor {
            Some(monitor) => {
                let position = monitor.position();
                let size = monitor.size();
                (
                    position.x as f32,
                    position.y as f32,
                    position.x as f32 + size.width as f32,
                    position.y as f32 + size.height as f32,
                )
            }
            None => {
                let size = self.window.inner_size();
                (0.0, 0.0, size.width as f32, size.height as f32)
            }
        }
    }

    pub fn presented(&self) -> bool {
        self.first_frame_done
            && !self.hidden
            && !self.hide_live2d_model
            && !self.renderer.is_fused()
    }

    /// Hides or shows the role window.
    pub fn set_hidden(&mut self, hidden: bool) {
        self.hidden = hidden;
        if hidden {
            self.reset_music();
        }
        self.sync_visibility();
    }

    fn sync_visibility(&self) {
        #[cfg(target_os = "macos")]
        pet_window::macos::set_visible(
            &self.window,
            // Ordering the transparent, borderless window front must precede
            // its first drawable. Waiting for first_frame_done deadlocks Metal.
            !self.hidden && !self.hide_live2d_model,
        );
        #[cfg(not(target_os = "macos"))]
        self.window
            .set_visible(self.first_frame_done && !self.hidden && !self.hide_live2d_model);
        // Also applies in OBS mode, where APPWINDOW is retained for capture.
        #[cfg(windows)]
        self.window.set_skip_taskbar(true);
    }

    fn play_random_motion(&mut self) -> bool {
        pet_input::matching::random_non_idle_motion(
            &self.info.motion_groups,
            &mut pet_util::Rng::from_entropy(),
        )
        .is_some_and(|name| self.model.play_motion(name))
    }

    /// Plays a random motion from the radial menu.
    pub fn play_menu_motion(&mut self, now: f64) {
        if self.play_random_motion() {
            // Menu-triggered clips need the same rest transition as clicks.
            self.behavior.note_triggered_motion(now);
        }
    }

    /// Triggers an emotion displacement.
    pub fn trigger_window_motion(&mut self, kind: WindowMotionKind, intensity: u8, now: f64) {
        self.behavior.trigger_window_motion(kind, intensity, now);
        if self.behavior.window_motion_active() {
            self.reset_music();
        }
    }

    /// Model path of this role for the About page.
    pub fn model_path(&self) -> &Path {
        Path::new(&self.entry.path)
    }

    /// Model entry snapshot with the latest placement.
    pub fn entry(&self) -> ModelEntry {
        let mut entry = self.entry.clone();
        entry.record_position(self.placement.clone());
        entry
    }

    /// Applies a new model to this role without recreating the window.
    pub fn swap_model(
        &mut self,
        entry: &ModelEntry,
        cache: &ModelCache,
        config: &Config,
    ) -> RoleResult<()> {
        let mut model = if entry.pet_mode == pet_config::PetMode::Pixel {
            let path = entry
                .extras
                .get("pixel_path")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| RoleError::Window("pixel path missing".into()))?;
            ModelHandle::load(Path::new(path))?
        } else {
            let resolved = cache.resolve(&entry.path)?;
            ModelHandle::load(&resolved.model_path)?
        };
        let info = model.info().clone();
        let bounds = content_size(model.meshes()).ok_or(RoleError::NoBounds)?;
        let layout = layout_for_model(&model, bounds, config, entry);
        let dpr = self.window.scale_factor();
        let scale = config.effective_scale_percent();
        let (width, height) = layout.window_size(scale, dpr);
        let matrix = layout.matrix(model.flips_y());
        let model_gpu = upload(&self.renderer, &model, matrix)?;
        if self.hidden || self.hide_live2d_model || config.hide_live2d_model {
            self.renderer.gpu().queue.submit([]);
        }
        let textures = Self::take_hit_textures(&mut model);

        self.model = model;
        self.model_gpu = model_gpu;
        self.pending_upload = PendingUpload::default();
        self.textures = textures;
        self.bounds = bounds;
        self.layout = layout;
        self.matrix = matrix;
        self.music.reset();
        self.music_scale = 1.0;
        self.info = info;
        self.entry = entry.clone();
        self.character = entry.character.clone();
        self.costume = entry.costume.clone();
        self.stability.reset();

        let (x, y, old_width, old_height) = self.window_rect().unwrap_or((
            self.base_position.0,
            self.base_position.1,
            width,
            height,
        ));
        self.request_size(width, height);
        let mut saved = entry.active_placement().clone();
        #[cfg(target_os = "linux")]
        if self.wayland.is_some() {
            saved = placement::placement_at_scale(&saved, dpr);
        }
        #[cfg(target_os = "macos")]
        {
            saved = placement::placement_at_scale(&saved, dpr);
        }
        if saved.is_unset() {
            saved.x = x + old_width as i32 - width as i32;
            saved.y = y + old_height as i32 - height as i32;
        }
        let monitors = self.monitors();
        let target = placement::resolve_position(
            &saved,
            (width, height),
            &monitors,
            monitors.iter().find(|m| m.is_primary),
        );
        self.set_position(target.x, target.y);
        self.base_position = (target.x, target.y);
        self.model.set_auto_blink(true);
        self.model.set_auto_breath(true);
        self.behavior = RoleBehavior::new(pet_util::Rng::from_entropy().next_u64());
        self.set_behavior_config(config);
        self.renderer
            .set_quality(render_quality(&self.model, config));
        let (x, y) = self.behavior.drag();
        self.model.set_drag(x, y);
        for command in self.behavior.start(0.0) {
            self.apply_command(&command);
        }
        let title = format!("{}-{}", self.character, self.costume);
        #[cfg(target_os = "linux")]
        let title = self
            .wayland
            .as_ref()
            .map_or_else(|| title.clone(), |desktop| desktop.title(&title));
        self.window.set_title(&title);
        self.renderer.resize(PhysicalSize::new(width, height), dpr);
        self.record_placement();
        info!(character = %entry.character, costume = %entry.costume, "model hot-swapped");
        Ok(())
    }

    fn take_hit_textures(model: &mut ModelHandle) -> Arc<Vec<AlphaTexture>> {
        // Consume one texture at a time: release its RGBA allocation as soon as
        // its alpha has been extracted. The GPU owns the unchanged full pixels.
        let mut rgba_bytes = 0;
        let textures: Vec<_> = model
            .take_textures()
            .into_iter()
            .map(|texture| {
                rgba_bytes += texture.rgba().len();
                AlphaTexture::from(texture)
            })
            .collect();
        let alpha_bytes: usize = textures.iter().map(AlphaTexture::byte_len).sum();
        info!(
            alpha_bytes,
            released_rgba_bytes = rgba_bytes,
            "CPU textures reduced to lossless alpha"
        );
        Arc::new(textures)
    }

    /// Applies the OBS capture style without recreating the window.
    pub fn apply_obs_capture(&self, enabled: bool) {
        #[cfg(not(windows))]
        let _ = enabled;
        #[cfg(windows)]
        if let Some(hwnd) = win32::hwnd_of(&self.window) {
            if let Err(error) = win32::apply_pet_style(hwnd, enabled) {
                warn!(%error, "could not apply pet window styles");
            }
            self.window.set_skip_taskbar(true);
        }
    }

    /// Current drawable count for diagnostics.
    pub fn drawable_count(&self) -> usize {
        self.model_gpu.drawable_count()
    }

    /// Radius used by the head-tracking / approach checks.
    pub fn size(&self) -> (u32, u32) {
        let size = self.window.inner_size();
        (size.width, size.height)
    }

    /// Physical units per point in the compositor's global coordinate space.
    pub fn desktop_scale(&self) -> f64 {
        #[cfg(target_os = "linux")]
        if self.wayland.is_some() {
            return self.window.scale_factor();
        }
        if cfg!(target_os = "macos") {
            self.window.scale_factor()
        } else {
            1.0
        }
    }

    fn desktop_cursor(&self) -> Option<(f32, f32)> {
        #[cfg(windows)]
        {
            win32::cursor_position()
        }
        #[cfg(target_os = "macos")]
        {
            pet_window::macos::cursor_position(&self.window)
        }
        #[cfg(target_os = "linux")]
        {
            if let Some(desktop) = &self.wayland {
                return desktop.pointer(self.window.scale_factor());
            }
            pet_window::x11::cursor_position()
        }
        #[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
        {
            None
        }
    }
}

/// Applies a mouse-button state, returning whether the press was on the model.
pub fn is_left(state: ElementState, button: MouseButton) -> bool {
    state == ElementState::Pressed && button == MouseButton::Left
}

fn render_quality(model: &ModelHandle, config: &Config) -> Live2dQuality {
    // Always use native resolution without SMAA for pixel art.
    if matches!(model, ModelHandle::Sprite(_)) {
        Live2dQuality::Balanced
    } else {
        config.live2d_quality
    }
}

fn upload(
    renderer: &SceneRenderer,
    model: &ModelHandle,
    matrix: neocari::core::Matrix44,
) -> Result<ModelGpu, RenderError> {
    if let ModelHandle::Sprite(sprite) = model {
        ModelGpu::new_pixel_atlas(
            renderer.gpu(),
            renderer.format(),
            &sprite.textures()[0],
            sprite.displayed,
        )
    } else if let Some(vrm) = model.vrm() {
        ModelGpu::new_vrm(renderer.gpu(), vrm, matrix, renderer.format())
    } else {
        renderer.upload_model(model.meshes(), model.textures(), matrix)
    }
}

fn behavior_settings(config: &Config, entry: &ModelEntry) -> RoleBehaviorConfig {
    let mut settings = RoleBehaviorConfig::from(config);
    if let Some(actions) = config.model_action_settings.get(&entry.action_key()) {
        settings.click_actions = actions.clone();
    }
    if entry.pet_mode == pet_config::PetMode::Pixel {
        settings.idle_actions = false;
        settings.random_actions = false;
        settings.head_tracking = false;
        settings.mutual_gaze = false;
        settings.default_motion.clear();
        settings.default_expression.clear();
    }
    settings
}

fn layout_for_model(
    model: &ModelHandle,
    bounds: pet_window::sizing::Bounds,
    config: &Config,
    entry: &ModelEntry,
) -> ModelLayout {
    if entry.pet_mode == pet_config::PetMode::Pixel {
        return ModelLayout::pixel(bounds);
    }
    if config.moc_legacy_framing_enabled {
        if let Some(layout) = model
            .moc_canvas_matrix()
            .and_then(|matrix| ModelLayout::moc_canvas(model.info().canvas_width, matrix))
        {
            return layout;
        }
    }
    let upper_body =
        upper_body_bounds(model.meshes(), model.face_height(), model.flips_y()).unwrap_or(bounds);
    let layout = ModelLayout::from_upper_body(bounds, upper_body, model.format());
    if model.format() == pet_config::ModelFormat::Moc3
        && config
            .extras
            .get("moc3_leg_crop_enabled")
            .and_then(serde_json::Value::as_bool)
            .unwrap_or(false)
    {
        layout.crop_bottom(
            config
                .extras
                .get("moc3_visible_height")
                .and_then(serde_json::Value::as_f64)
                .unwrap_or(800.0) as f32
                / 800.0,
        )
    } else {
        layout
    }
}

fn tracking_reference(scale_percent: f32, dpr: f64) -> (f32, f32) {
    let scale = (scale_percent / 100.0) * dpr as f32;
    (
        TRACK_REFERENCE_WINDOW_WIDTH * scale,
        TRACK_REFERENCE_WINDOW_HEIGHT * scale,
    )
}

#[cfg(test)]
mod pixel_memory_tests {
    use super::{ModelHandle, Role};
    use std::{path::Path, sync::Arc};

    fn sprite() -> ModelHandle {
        ModelHandle::load(&Path::new(env!("CARGO_MANIFEST_DIR")).join("../../pixels/arisa.webp"))
            .unwrap()
    }

    #[test]
    fn pixel_renderer_keeps_one_decoded_atlas_and_only_alpha_after_upload() {
        let mut model = sprite();
        assert_eq!(model.textures().len(), 1);
        let atlas = &model.textures()[0];
        let bytes = atlas.rgba().len();
        assert!(bytes > 10 * 1024 * 1024);
        let width = atlas.width();
        let samples: Vec<_> = atlas
            .rgba()
            .as_chunks::<4>()
            .0
            .iter()
            .enumerate()
            .step_by(521)
            .map(|(i, pixel)| (i as u32 % width, i as u32 / width, pixel[3]))
            .collect();
        assert!(samples.iter().any(|&(_, _, alpha)| alpha > 0));
        assert!(samples.iter().any(|&(_, _, alpha)| alpha == 0));

        // The production upload path transfers the single CPU image to
        // hit testing. Subsequent animation must not recreate the RGBA copy.
        let hit = Role::take_hit_textures(&mut model);
        assert_eq!(hit.len(), 1);
        assert!(hit[0].byte_len() <= bytes / 4);
        for (x, y, expected) in samples {
            assert_eq!(hit[0].texel_alpha(x, y), expected);
        }
        for _ in 0..16 {
            assert!(model.update(0.375));
            assert!(model.textures().is_empty());
        }
    }

    #[test]
    fn retiring_an_animating_sprite_releases_its_hit_data() {
        let mut model = sprite();
        let textures = Role::take_hit_textures(&mut model);
        let retired = Arc::downgrade(&textures);
        assert!(model.play_motion("waving"));
        assert!(model.update(0.1));
        let ModelHandle::Sprite(sprite) = &model else {
            panic!("WebP did not load as a pixel sprite");
        };
        assert!(sprite.player.triggered());
        assert!(retired.upgrade().is_some());
        // Player and Wander are fields of the model, with no timer owner.
        drop((model, textures));
        assert!(retired.upgrade().is_none());
    }
}

#[cfg(test)]
mod drag_tests {
    use super::DragState;

    #[test]
    fn drag_samples_preserve_the_press_units_on_a_negative_origin_display() {
        let mut drag = DragState {
            press_cursor_global: (-1500., 800.),
            press_window: (-1600, 700),
            press_scale: 2.,
            moved: false,
            total: (0., 0.),
        };
        assert_eq!(drag.advance((-1498., 802.), 2.), None);
        assert!(!drag.moved);
        assert_eq!(drag.advance((-740., 404.), 1.), Some((-790, 354)));
        assert_eq!(drag.total, (20., 8.));
        assert_eq!(drag.advance((-740., 404.), 1.), None);
        assert_eq!(drag.advance((-1470., 804.), 2.), Some((-1570, 704)));
        assert_eq!(drag.total, (30., 4.));
        assert_eq!(drag.advance((f32::NAN, 0.), 2.), None);
        assert_eq!(drag.total, (30., 4.));
    }
}
