//! Cubism 3/4/5 (`.moc3`) adapter.
//!
//! Neocari's [`neocari::assets::RuntimeModel`] exposes parameters, physics, pose and
//! meshes but no animation players, so this adapter owns motion playback,
//! expressions, blinking and breathing, and reproduces the frame order from
//! `examples/show_model.rs::advance_model_frame` (spec §2.3):
//!
//! ```text
//! reset_parameters → reset_part_opacities
//!   → drag/blink/breath overrides → motion tick/apply → expression tick/apply
//!   → apply_parameter_overrides → apply_physics(dt) → apply_pose(dt) → update_meshes
//! ```

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use neocari::assets::{load_model_runtime, DecodedTexture, RuntimeModel};
use neocari::expression::{load_expression, ExpressionManager};
use neocari::json::{Expression3, Motion3};
use neocari::moc3::Moc3DrawableMesh;
use neocari::motion::{load_motion, MotionPlayer};
use pet_config::ModelFormat;
use pet_util::Rng;

use crate::blink::BlinkBreath;
use crate::transition::PoseTransition;
use crate::{Live2dError, ModelInfo};

/// Parameter ids used for cursor tracking on Bandori `.moc3` models.
const PARAM_ANGLE_X: &str = "ParamAngleX";
const PARAM_ANGLE_Y: &str = "ParamAngleY";
const PARAM_ANGLE_Z: &str = "ParamAngleZ";
const PARAM_BODY_ANGLE_X: &str = "ParamBodyAngleX";
const PARAM_EYE_BALL_X: &str = "ParamEyeBallX";
const PARAM_EYE_BALL_Y: &str = "ParamEyeBallY";
const PARAM_BREATH: &str = "ParamBreath";
const PARAM_MOUTH_OPEN_Y: &str = "ParamMouthOpenY";
/// Fallback eye ids when `model3.json` declares no `EyeBlink` group.
const FALLBACK_EYE_IDS: [&str; 2] = ["ParamEyeLOpen", "ParamEyeROpen"];
/// Maximum head yaw/pitch in degrees (matches Cubism's default parameter range).
const MAX_ANGLE_DEGREES: f32 = 30.0;

// Same acceleration-limited drag smoothing as Neocari's Cubism 2 target point.
const SMOOTH_FRAME_RATE: f32 = 30.0;
const SMOOTH_TIME_TO_MAX_SPEED: f32 = 0.15;
const SMOOTH_MAX_V: f32 = (40.0 / 7.5) / SMOOTH_FRAME_RATE;
const SMOOTH_FRAME_TO_MAX_SPEED: f32 = SMOOTH_TIME_TO_MAX_SPEED * SMOOTH_FRAME_RATE;
const SMOOTH_EPSILON: f32 = 0.01;

struct PlayingMotion {
    group: String,
    player: MotionPlayer,
}

/// Cubism 3+ model plus motion/expression/blink plumbing.
pub struct Moc3Adapter {
    model: RuntimeModel,
    model_dir: PathBuf,
    info: ModelInfo,
    motion_paths: HashMap<String, Vec<PathBuf>>,
    expression_paths: HashMap<String, PathBuf>,
    motion_cache: HashMap<PathBuf, Motion3>,
    expression_cache: HashMap<String, Expression3>,
    /// Re LIVE rigs need the settled Normal1 pose whenever no clip is playing.
    neutral_pose: Option<MotionPlayer>,
    player: Option<PlayingMotion>,
    /// Cross-fades the pose across motion starts, ends and replacements.
    transition: PoseTransition,
    expressions: ExpressionManager,
    blink: BlinkBreath,
    eye_blink_ids: Vec<String>,
    has_breath: bool,
    view: (f32, f32),
    drag_target: (f32, f32),
    drag_velocity: (f32, f32),
    drag_last_time: Option<f32>,
    time: f32,
    mouth_open: f32,
    mouth_form: f32,
}

impl Moc3Adapter {
    /// Loads a `.model3.json` and indexes its motions and expressions.
    pub fn load(model_path: &Path) -> Result<Self, Live2dError> {
        let model = load_model_runtime(model_path).map_err(|source| Live2dError::Load {
            path: model_path.display().to_string(),
            source,
        })?;
        let model_dir = model_path
            .parent()
            .ok_or_else(|| Live2dError::NoParent(model_path.display().to_string()))?
            .to_path_buf();

        let mut motion_paths: HashMap<String, Vec<PathBuf>> = HashMap::new();
        let mut motion_groups = Vec::new();
        let mut expression_paths = HashMap::new();
        let mut expression_names = Vec::new();
        {
            let json = model.runtime().model();
            for (group, references) in json.motions() {
                let files: Vec<PathBuf> = references
                    .iter()
                    .map(|reference| model_dir.join(reference.file()))
                    .collect();
                if files.is_empty() {
                    continue;
                }
                motion_groups.push(group.clone());
                motion_paths.insert(group.clone(), files);
            }
            for reference in json.expressions() {
                expression_names.push(reference.name().to_owned());
                expression_paths.insert(
                    reference.name().to_owned(),
                    model_dir.join(reference.file()),
                );
            }
        }

        let canvas = model.runtime().canvas();
        let mut eye_blink_ids = Vec::new();
        for group in model.runtime().model().groups() {
            if group.name().eq_ignore_ascii_case("EyeBlink") {
                eye_blink_ids.extend(group.ids().iter().cloned());
            }
        }
        if eye_blink_ids.is_empty() {
            eye_blink_ids.extend(FALLBACK_EYE_IDS.iter().map(|id| (*id).to_owned()));
        }
        let has_breath = model
            .runtime()
            .parameter_ids()
            .iter()
            .any(|id| id == PARAM_BREATH);

        let info = ModelInfo {
            format: ModelFormat::Moc3,
            motion_groups,
            expression_names,
            texture_count: model.textures().len(),
            canvas_width: canvas.width() as f32,
            canvas_height: canvas.height() as f32,
        };

        let seed = pet_util::Rng::from_entropy().next_u64();
        let mut adapter = Self {
            model,
            model_dir,
            info,
            motion_paths,
            expression_paths,
            motion_cache: HashMap::new(),
            expression_cache: HashMap::new(),
            neutral_pose: None,
            player: None,
            transition: PoseTransition::default(),
            expressions: ExpressionManager::new(),
            blink: BlinkBreath::new(seed),
            eye_blink_ids,
            has_breath,
            view: (0.0, 0.0),
            drag_target: (0.0, 0.0),
            drag_velocity: (0.0, 0.0),
            drag_last_time: None,
            time: 0.0,
            mouth_open: 0.0,
            mouth_form: 0.0,
        };
        // Re LIVE exports mark Normal1 as looping, but its opening gesture
        // does not join its last frame. Keep only the settled sample at rest.
        if adapter.info.default_motion_group() == Some("Normal1")
            && ["Normal2", "Normal3", "Greet1"]
                .iter()
                .all(|group| adapter.info.has_motion_group(group))
        {
            adapter.neutral_pose = adapter.group_motion("Normal1").map(|motion| {
                let mut pose = MotionPlayer::new_once(motion);
                pose.tick(pose.motion().meta().duration());
                pose
            });
        }
        Ok(adapter)
    }

    /// Static model facts.
    pub fn info(&self) -> &ModelInfo {
        &self.info
    }

    /// Current meshes.
    pub fn meshes(&self) -> &[Moc3DrawableMesh] {
        self.model.runtime().meshes()
    }

    /// Decoded textures.
    pub fn textures(&self) -> &[DecodedTexture] {
        self.model.textures()
    }

    /// Transfers CPU texture pixels out of the runtime after GPU upload.
    pub fn take_textures(&mut self) -> Vec<DecodedTexture> {
        self.model.take_textures()
    }

    /// Advances one frame (see the module docs for the exact order).
    pub fn update(&mut self, delta_seconds: f32) -> bool {
        let delta = delta_seconds.clamp(0.0, 0.25);
        self.smooth_drag(delta);
        let mut rng = Rng::seeded(
            self.player
                .as_ref()
                .map_or(1, |player| player.player.time() as u64 + 7),
        );
        let _ = &mut rng; // blink has its own generator
        let blink = self.blink.tick(delta);

        let Self {
            model,
            neutral_pose,
            player,
            transition,
            expressions,
            eye_blink_ids,
            view,
            mouth_open,
            mouth_form,
            has_breath,
            ..
        } = self;
        let runtime = model.runtime_mut();
        runtime.reset_parameters();
        runtime.reset_part_opacities();

        // Tracking / blink / breath / mouth go through the override channel so the
        // motion curves cannot fight them (spec §2.3: overrides are applied last).
        runtime.set_parameter_override(PARAM_ANGLE_X, view.0 * MAX_ANGLE_DEGREES);
        runtime.set_parameter_override(PARAM_ANGLE_Y, view.1 * MAX_ANGLE_DEGREES);
        runtime.set_parameter_override(PARAM_ANGLE_Z, 0.0);
        runtime.set_parameter_override(PARAM_BODY_ANGLE_X, view.0 * MAX_ANGLE_DEGREES * 0.3);
        runtime.set_parameter_override(PARAM_EYE_BALL_X, view.0);
        runtime.set_parameter_override(PARAM_EYE_BALL_Y, view.1);
        for id in eye_blink_ids.iter() {
            runtime.set_parameter_override(id, blink.eye_open);
        }
        if *has_breath {
            runtime.set_parameter_override(PARAM_BREATH, blink.breath);
        }
        if *mouth_open > 0.0 {
            runtime.set_parameter_override(PARAM_MOUTH_OPEN_Y, *mouth_open);
            runtime.set_parameter_override("ParamMouthForm", *mouth_form);
        }

        let mut motion_ended = false;
        if let Some(playing) = player.as_mut() {
            playing.player.tick(delta);
            playing.player.apply(runtime);
            if playing.player.is_finished() {
                *player = None;
                motion_ended = true;
            }
        } else if let Some(pose) = neutral_pose {
            pose.apply(runtime);
        }

        expressions.tick(delta);
        expressions.apply(runtime);

        // Ease the pose that was on screen into the live one. This runs before the
        // overrides so drag/blink stay immediate, and before physics so the sway is
        // still simulated on the blended pose.
        if let Some(weight) = transition.advance(delta) {
            let parameter_count = runtime.parameter_values().len();
            for index in 0..parameter_count {
                let Some(live) = runtime.parameter_value_by_index(index) else {
                    continue;
                };
                let value = transition.blend_parameter(index, live, weight);
                runtime.set_parameter_by_index(index, value);
            }
            let part_count = runtime.part_count();
            for index in 0..part_count {
                let live = runtime.part_opacity_override_by_index(index);
                if let Some(value) = transition.blend_part_opacity(index, live, weight) {
                    runtime.set_part_opacity_by_index(index, value);
                }
            }
        }

        runtime.apply_parameter_overrides();
        runtime.apply_physics(delta);
        runtime.apply_pose(delta);

        if runtime.update_meshes().is_none() {
            tracing::warn!("moc3 mesh rebuild failed");
            return false;
        }

        // A clip that ended on its own keeps its final pose for this frame; start
        // the fade from there so dropping the player cannot snap to the default.
        if motion_ended {
            begin_pose_fade(transition, model);
        }
        true
    }

    /// Plays the first motion of a group.
    ///
    /// The pose on screen is kept as the source of a short cross-fade, so
    /// replacing a running clip never snaps.
    pub fn play_motion(&mut self, group: &str) -> bool {
        self.play_motion_with_looping(group, false)
    }

    /// Restores the Re LIVE neutral pose or loops a regular resting motion.
    pub fn play_rest_motion(&mut self, group: &str) -> bool {
        if group == "Normal1" && self.neutral_pose.is_some() {
            // A finished click has already started fading back to this pose.
            // Only interrupt and fade if the feedback timeout cut a clip short.
            if self.player.take().is_some() {
                self.begin_pose_fade();
            }
            return true;
        }
        self.play_motion_with_looping(group, true)
    }

    fn play_motion_with_looping(&mut self, group: &str, looping: bool) -> bool {
        let Some(motion) = self.group_motion(group) else {
            return false;
        };
        self.begin_pose_fade();
        self.player = Some(PlayingMotion {
            group: group.to_owned(),
            player: MotionPlayer::with_looping(motion, looping),
        });
        true
    }

    fn group_motion(&mut self, group: &str) -> Option<Motion3> {
        let Some(paths) = self.motion_paths.get(group) else {
            tracing::warn!(group, "unknown moc3 motion group");
            return None;
        };
        let path = paths.first()?;
        match self.motion_cache.get(path) {
            Some(motion) => Some(motion.clone()),
            None => match load_motion(path) {
                Ok(motion) => {
                    self.motion_cache.insert(path.clone(), motion.clone());
                    Some(motion)
                }
                Err(error) => {
                    tracing::warn!(group, path = %path.display(), %error, "failed to load motion");
                    None
                }
            },
        }
    }

    /// Cross-fade length for motion changes, in seconds.
    pub fn motion_fade_seconds(&self) -> f32 {
        self.transition.duration()
    }

    /// Replaces the cross-fade length; `0.0` restores instant switching.
    pub fn set_motion_fade_seconds(&mut self, seconds: f32) {
        self.transition.set_duration(seconds);
    }

    /// Whether a motion change is currently being cross-faded.
    pub fn is_transitioning(&self) -> bool {
        self.transition.is_active()
    }

    /// Captures the current pose as the source of the next cross-fade.
    fn begin_pose_fade(&mut self) {
        begin_pose_fade(&mut self.transition, &self.model);
    }

    /// Plays an expression by name.
    pub fn play_expression(&mut self, name: &str) -> bool {
        let Some(path) = self.expression_paths.get(name).cloned() else {
            tracing::warn!(name, "unknown moc3 expression");
            return false;
        };
        let expression = match self.expression_cache.get(name) {
            Some(expression) => expression.clone(),
            None => match load_expression(&path) {
                Ok(expression) => {
                    self.expression_cache
                        .insert(name.to_owned(), expression.clone());
                    expression
                }
                Err(error) => {
                    tracing::warn!(name, path = %path.display(), %error, "failed to load expression");
                    return false;
                }
            },
        };
        self.expressions.play(expression);
        true
    }

    /// Fades every active expression out.
    pub fn clear_expression(&mut self) {
        self.expressions.stop_all();
    }

    /// Number of expressions still being blended (including fading ones).
    pub fn active_expression_count(&self) -> usize {
        self.expressions.active_expression_count()
    }

    /// Stops motions and expressions, fading the current pose out.
    pub fn stop_motions(&mut self) {
        self.begin_pose_fade();
        self.player = None;
        self.expressions.stop_all();
    }

    /// Whether the running motion finished (no motion counts as finished).
    pub fn is_motion_finished(&self) -> bool {
        self.player
            .as_ref()
            .map(|playing| playing.player.is_finished())
            .unwrap_or(true)
    }

    /// Group currently playing.
    pub fn active_motion_group(&self) -> Option<&str> {
        self.player.as_ref().map(|playing| playing.group.as_str())
    }

    /// Advances the acceleration-limited drag smoother used for the head and
    /// body angles. This mirrors Neocari's Cubism 2 target point, so `.moc3`
    /// tracking has the same natural lag as `.moc`.
    fn smooth_drag(&mut self, delta: f32) {
        let now = self.time + delta;
        self.time = now;
        let Some(last) = self.drag_last_time else {
            self.drag_last_time = Some(now);
            return;
        };
        let frame_weight = (now - last) * SMOOTH_FRAME_RATE;
        self.drag_last_time = Some(now);

        let max_acceleration = frame_weight * SMOOTH_MAX_V / SMOOTH_FRAME_TO_MAX_SPEED;
        let dx = self.drag_target.0 - self.view.0;
        let dy = self.drag_target.1 - self.view.1;
        if dx.abs() <= SMOOTH_EPSILON && dy.abs() <= SMOOTH_EPSILON {
            return;
        }

        let distance = (dx * dx + dy * dy).sqrt();
        let velocity_x = SMOOTH_MAX_V * dx / distance;
        let velocity_y = SMOOTH_MAX_V * dy / distance;
        let mut acceleration_x = velocity_x - self.drag_velocity.0;
        let mut acceleration_y = velocity_y - self.drag_velocity.1;
        let acceleration =
            (acceleration_x * acceleration_x + acceleration_y * acceleration_y).sqrt();
        if acceleration > max_acceleration && acceleration > 0.0 {
            acceleration_x = acceleration_x * max_acceleration / acceleration;
            acceleration_y = acceleration_y * max_acceleration / acceleration;
        }
        self.drag_velocity.0 += acceleration_x;
        self.drag_velocity.1 += acceleration_y;

        let max_velocity = 0.5
            * ((max_acceleration * max_acceleration + 16.0 * max_acceleration * distance
                - 8.0 * max_acceleration * distance)
                .sqrt()
                - max_acceleration);
        let current_velocity = (self.drag_velocity.0 * self.drag_velocity.0
            + self.drag_velocity.1 * self.drag_velocity.1)
            .sqrt();
        if current_velocity > max_velocity && current_velocity > 0.0 {
            self.drag_velocity.0 = self.drag_velocity.0 * max_velocity / current_velocity;
            self.drag_velocity.1 = self.drag_velocity.1 * max_velocity / current_velocity;
        }

        if self.drag_velocity.0 * dx > 0.0 && self.drag_velocity.0.abs() > dx.abs() {
            self.drag_velocity.0 = dx;
        }
        if self.drag_velocity.1 * dy > 0.0 && self.drag_velocity.1.abs() > dy.abs() {
            self.drag_velocity.1 = dy;
        }

        self.view.0 += self.drag_velocity.0;
        self.view.1 += self.drag_velocity.1;
    }

    /// Drag target in normalized coordinates.
    pub fn set_drag(&mut self, x: f32, y: f32) {
        self.drag_target = (x.clamp(-1.0, 1.0), y.clamp(-1.0, 1.0));
    }

    /// Automatic blink toggle.
    pub fn set_auto_blink(&mut self, enabled: bool) {
        self.blink.set_enabled(enabled);
    }

    /// Automatic breath toggle.
    pub fn set_auto_breath(&mut self, enabled: bool) {
        self.blink.set_breath_enabled(enabled);
    }

    /// One-shot mouth opening.
    pub fn set_mouth_open(&mut self, value: f32) {
        self.mouth_open = value.clamp(0.0, 1.0);
    }

    pub fn set_lip_sync(&mut self, open: f32, form: f32) {
        self.set_mouth_open(open);
        self.mouth_form = form.clamp(-1.0, 1.0);
    }

    /// Bandori `.moc3` assets ship no `HitAreas`, so region detection uses
    /// coordinates only (spec §2.4 item 5).
    pub fn hit_test_area(&mut self, _x: f32, _y: f32) -> Option<String> {
        None
    }

    /// Folder containing the model file.
    pub fn model_dir(&self) -> &Path {
        &self.model_dir
    }

    /// Access to the raw Neocari runtime (tests, diagnostics).
    pub fn runtime(&self) -> &RuntimeModel {
        &self.model
    }
}

/// Snapshots the visible pose (parameters and part opacities) for a cross-fade.
fn begin_pose_fade(transition: &mut PoseTransition, model: &RuntimeModel) {
    let runtime = model.runtime();
    let parameters = runtime.parameter_values().to_vec();
    let part_opacities = (0..runtime.part_count())
        .map(|index| runtime.part_opacity_override_by_index(index))
        .collect::<Vec<_>>();
    transition.begin(&parameters, &part_opacities);
}
