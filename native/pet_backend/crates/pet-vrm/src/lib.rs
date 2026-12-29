//! Self-contained VRM 0.x/1.0 avatars. GPU-independent animation and physics.
mod animation;
mod material;
mod performance;
mod physics;
#[cfg(test)]
mod tests;
pub use material::Material;

use animation::Clip;
use glam::{Mat4, Quat, Vec3};
use neocari::{
    assets::DecodedTexture,
    moc3::{Moc3DrawableMesh, Moc3DrawableVertex},
};
use performance::{Face, MotionProfile, Transition};
use physics::Spring;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    path::Path,
    sync::Arc,
};

#[derive(Debug, thiserror::Error)]
pub enum VrmError {
    #[error("VRM I/O: {0}")]
    Io(#[from] std::io::Error),
    #[error("VRM glTF: {0}")]
    Gltf(#[from] gltf::Error),
    #[error("VRM JSON: {0}")]
    Json(#[from] serde_json::Error),
    #[error("VRM texture: {0}")]
    Image(#[from] image::ImageError),
    #[error("invalid or unsupported VRM: {0}")]
    Invalid(String),
}
type Result<T> = std::result::Result<T, VrmError>;

#[derive(Clone, Copy)]
pub(crate) struct Transform {
    pub t: Vec3,
    pub r: Quat,
    pub s: Vec3,
}
impl Transform {
    fn matrix(self) -> Mat4 {
        Mat4::from_scale_rotation_translation(self.s, self.r, self.t)
    }
}
pub(crate) struct Node {
    pub parent: Option<usize>,
    pub children: Vec<usize>,
    /// This node and all descendants in the model's depth-first update order.
    subtree: std::ops::Range<usize>,
    pub rest: Transform,
    pub pose: Transform,
    pub world: Mat4,
    pub rest_world: Mat4,
}

/// World vertices after morphing and skinning, shared by rendering and hit tests.
#[repr(C)]
#[derive(Clone, Copy, Debug, bytemuck::Pod, bytemuck::Zeroable)]
pub struct Vertex {
    pub position: [f32; 3],
    pub normal: [f32; 3],
    pub uv: [f32; 2],
}
struct BindVertex {
    position: Vec3,
    normal: Vec3,
    uv: [f32; 2],
    joints: [u16; 4],
    weights: [f32; 4],
}
struct Skin {
    joints: Vec<usize>,
    inverse: Vec<Mat4>,
    palette: Vec<Mat4>,
}

impl Skin {
    fn transform(&self, bind: &BindVertex, fallback: Mat4) -> Mat4 {
        // Rigid vertices (e.g. hair and accessories) already have a normalized
        // transform. Preserve the original summation order for blended weights.
        if bind.weights == [1., 0., 0., 0.] {
            return self.palette[bind.joints[0] as usize];
        }
        let mut mat = Mat4::ZERO;
        let mut total = 0.;
        for (&j, &w) in bind.joints.iter().zip(&bind.weights) {
            if w > 0. {
                mat += self.palette[j as usize] * w;
                total += w;
            }
        }
        if total > 1e-6 {
            mat * (1. / total)
        } else {
            fallback
        }
    }
}

/// Shared position and normal deltas for one morph target, in that order.
type MorphDeltas = (Arc<[Vec3]>, Arc<[Vec3]>);

/// Static u32-to-u16 remapping for one chunk of the CPU hit-test facade.
struct HitProjection {
    primitive: usize,
    sources: Box<[u32]>,
}
/// One indexed triangle draw. `vertices` are in orthographic view space.
pub struct Primitive {
    pub vertices: Vec<Vertex>,
    pub indices: Vec<u32>,
    pub material: usize,
    node: usize,
    skin: Option<usize>,
    bind: Vec<BindVertex>,
    morphs: Vec<MorphDeltas>,
    weights: Vec<f32>,
    mesh: usize,
}
struct Expression {
    name: String,
    binds: Vec<(usize, usize, f32)>,
}

pub struct VrmModel {
    pub primitives: Vec<Primitive>,
    pub materials: Vec<Material>,
    pub textures: Vec<DecodedTexture>,
    pub projected: Vec<Moc3DrawableMesh>,
    hit_projections: Vec<HitProjection>,
    active_morphs: Vec<(usize, f32)>,
    pub legacy: bool,
    pub(crate) nodes: Vec<Node>,
    pub(crate) order: Vec<usize>,
    pub(crate) humanoid: BTreeMap<String, usize>,
    skins: Vec<Skin>,
    pub(crate) springs: Vec<Spring>,
    pub(crate) colliders: Vec<physics::Collider>,
    pub motion_names: Vec<String>,
    pub expression_names: Vec<String>,
    clips: BTreeMap<String, Clip>,
    motion_profiles: BTreeMap<String, MotionProfile>,
    transition: Option<Transition>,
    last_pose: Vec<Transform>,
    finished_action: bool,
    active: Option<String>,
    time: f32,
    elapsed: f32,
    accumulator: f32,
    view: Mat4,
    expressions: Vec<Expression>,
    face: Face,
    blink: bool,
    breath: bool,
    drag: [f32; 2],
    mouth: f32,
    desktop_position: Option<(i32, i32)>,
}

fn smoothstep(t: f32) -> f32 {
    let t = t.clamp(0., 1.);
    t * t * (3. - 2. * t)
}
fn blend_pose(a: Transform, b: Transform, weight: f32) -> Transform {
    Transform {
        t: a.t.lerp(b.t, weight),
        r: a.r.slerp(b.r, weight).normalize(),
        s: a.s.lerp(b.s, weight),
    }
}

fn invalid(msg: &str) -> VrmError {
    VrmError::Invalid(msg.into())
}
fn idx(v: &Value) -> Option<usize> {
    v.as_u64().and_then(|n| usize::try_from(n).ok())
}
fn number(v: &Value, default: f32) -> f32 {
    v.as_f64()
        .map(|v| v as f32)
        .filter(|v| v.is_finite())
        .unwrap_or(default)
}
fn vec3(v: &Value, default: Vec3) -> Vec3 {
    if v.is_array() {
        Vec3::new(
            number(&v[0], default.x),
            number(&v[1], default.y),
            number(&v[2], default.z),
        )
    } else if v.is_object() {
        Vec3::new(
            number(&v["x"], default.x),
            number(&v["y"], default.y),
            number(&v["z"], default.z),
        )
    } else {
        default
    }
}
pub(crate) fn document(bytes: &[u8]) -> Result<(gltf::Gltf, Value)> {
    let gltf = gltf::Gltf::from_slice(bytes)?;
    let glb = gltf::binary::Glb::from_slice(bytes)?;
    let json = serde_json::from_slice(&glb.json)?;
    if gltf
        .buffers()
        .any(|b| !matches!(b.source(), gltf::buffer::Source::Bin))
    {
        return Err(invalid("VRM/VRMA must embed all buffers"));
    }
    Ok((gltf, json))
}
pub(crate) fn nodes(gltf: &gltf::Gltf) -> Result<(Vec<Node>, Vec<usize>)> {
    let mut nodes: Vec<_> = gltf
        .nodes()
        .map(|n| {
            let (t, r, s) = n.transform().decomposed();
            let rest = Transform {
                t: Vec3::from(t),
                r: Quat::from_array(r).normalize(),
                s: Vec3::from(s),
            };
            Node {
                parent: None,
                children: n.children().map(|n| n.index()).collect(),
                subtree: 0..0,
                rest,
                pose: rest,
                world: Mat4::IDENTITY,
                rest_world: Mat4::IDENTITY,
            }
        })
        .collect();
    for i in 0..nodes.len() {
        for slot in 0..nodes[i].children.len() {
            let child = nodes[i].children[slot];
            if nodes[child].parent.replace(i).is_some() {
                return Err(invalid("node has multiple parents"));
            }
        }
    }
    let mut order = Vec::with_capacity(nodes.len());
    let mut pending: Vec<_> = (0..nodes.len())
        .filter(|&i| nodes[i].parent.is_none())
        .collect();
    while let Some(i) = pending.pop() {
        nodes[i].subtree = order.len()..order.len() + 1;
        order.push(i);
        pending.extend_from_slice(&nodes[i].children);
    }
    if order.len() != nodes.len() {
        return Err(invalid("cyclic node hierarchy"));
    }
    // Depth-first traversal keeps each subtree contiguous. Propagate the
    // exclusive end up the tree once, including branches not driven by springs.
    for &i in order.iter().rev() {
        if let Some(parent) = nodes[i].parent {
            nodes[parent].subtree.end = nodes[parent].subtree.end.max(nodes[i].subtree.end);
        }
    }
    update_world(&mut nodes, &order);
    for node in &mut nodes {
        node.rest_world = node.world;
    }
    Ok((nodes, order))
}
pub(crate) fn update_world(nodes: &mut [Node], order: &[usize]) {
    for &i in order {
        nodes[i].world = nodes[i]
            .parent
            .map(|p| nodes[p].world)
            .unwrap_or(Mat4::IDENTITY)
            * nodes[i].pose.matrix();
    }
}

fn update_subtree(nodes: &mut [Node], order: &[usize], root: usize) {
    let subtree = &order[nodes[root].subtree.clone()];
    update_world(nodes, subtree);
}

fn load_textures(gltf: &gltf::Gltf, blob: &[u8]) -> Result<Vec<DecodedTexture>> {
    let mut image_uses = vec![0usize; gltf.images().len()];
    for texture in gltf.textures() {
        image_uses[texture.source().index()] += 1;
    }
    let mut images: Vec<_> = gltf
        .images()
        .map(|im| {
            if image_uses[im.index()] == 0 {
                return Ok(None);
            }
            let gltf::image::Source::View { view, .. } = im.source() else {
                return Err(invalid("VRM images must be embedded"));
            };
            let data = blob
                .get(view.offset()..view.offset() + view.length())
                .ok_or_else(|| invalid("image outside buffer"))?;
            let rgba = image::load_from_memory(data)?.into_rgba8();
            Ok(Some(DecodedTexture::new(
                rgba.width(),
                rgba.height(),
                rgba.into_raw(),
            )))
        })
        .collect::<Result<_>>()?;
    let mut textures = Vec::with_capacity(gltf.textures().len());
    for texture in gltf.textures() {
        let source = texture.source().index();
        image_uses[source] -= 1;
        // Move the final reference instead of retaining a second decoded
        // copy of every PNG throughout model/animation loading.
        let image = if image_uses[source] == 0 {
            images[source].take().unwrap()
        } else {
            images[source].as_ref().unwrap().clone()
        };
        textures.push(image);
    }
    Ok(textures)
}

// Accessor indices identify immutable streams within this document, including
// sparse accessors. Decode shared targets only once, even across mesh instances.
fn morph_attribute(
    cache: &mut HashMap<usize, Arc<[Vec3]>>,
    accessor: Option<gltf::Accessor<'_>>,
    values: Option<impl Iterator<Item = [f32; 3]>>,
) -> Arc<[Vec3]> {
    let Some(accessor) = accessor else {
        return Arc::default();
    };
    Arc::clone(
        cache
            .entry(accessor.index())
            .or_insert_with(|| values.into_iter().flatten().map(Vec3::from).collect()),
    )
}

impl VrmModel {
    pub fn load(path: &Path) -> Result<Self> {
        let (gltf, json) = document(&std::fs::read(path)?)?;
        let legacy = json["extensions"]["VRM"].is_object();
        let vrm = &json["extensions"][if legacy { "VRM" } else { "VRMC_vrm" }];
        if !vrm.is_object() {
            return Err(invalid("missing VRM / VRMC_vrm extension"));
        }
        let blob = gltf
            .blob
            .as_deref()
            .ok_or_else(|| invalid("missing GLB binary"))?;
        let (nodes, order) = nodes(&gltf)?;
        let mut humanoid = BTreeMap::new();
        if legacy {
            for bone in vrm["humanoid"]["humanBones"]
                .as_array()
                .into_iter()
                .flatten()
            {
                if let (Some(name), Some(i)) = (bone["bone"].as_str(), idx(&bone["node"])) {
                    // VRM0 names the three thumb bones differently from VRMA/VRM1.
                    let name = match name {
                        "leftThumbProximal" => "leftThumbMetacarpal",
                        "leftThumbIntermediate" => "leftThumbProximal",
                        "rightThumbProximal" => "rightThumbMetacarpal",
                        "rightThumbIntermediate" => "rightThumbProximal",
                        _ => name,
                    };
                    humanoid.insert(name.into(), i);
                }
            }
        } else if let Some(bones) = vrm["humanoid"]["humanBones"].as_object() {
            for (name, bone) in bones {
                if let Some(i) = idx(&bone["node"]) {
                    humanoid.insert(name.clone(), i);
                }
            }
        }
        if !humanoid.contains_key("hips") || humanoid.values().any(|&i| i >= nodes.len()) {
            return Err(invalid("invalid humanoid bones"));
        }
        let mut textures = load_textures(&gltf, blob)?;
        let mut materials = gltf
            .materials()
            .map(|m| Material::load(m, &json, vrm, legacy, textures.len()))
            .collect::<Result<Vec<_>>>()?;
        let default_material = materials.len();
        materials.push(Material::default());
        let white_texture = textures.len();
        textures.push(DecodedTexture::new(1, 1, vec![255; 4]));
        for material in &mut materials {
            material.hit_texture = if material.alpha_mode == 0 {
                white_texture
            } else {
                material.texture.unwrap_or(white_texture)
            };
        }
        let skins = gltf
            .skins()
            .map(|s| {
                let joints: Vec<_> = s.joints().map(|n| n.index()).collect();
                let inverse = s
                    .reader(|_| Some(blob))
                    .read_inverse_bind_matrices()
                    .map(|it| it.map(|m| Mat4::from_cols_array_2d(&m)).collect())
                    .unwrap_or_else(|| vec![Mat4::IDENTITY; joints.len()]);
                let palette = vec![Mat4::IDENTITY; joints.len().min(inverse.len())];
                Skin {
                    joints,
                    inverse,
                    palette,
                }
            })
            .collect::<Vec<_>>();
        let mut primitives = Vec::new();
        let mut morph_cache = HashMap::new();
        for node in gltf.nodes() {
            if let Some(mesh) = node.mesh() {
                for p in mesh.primitives() {
                    if p.mode() != gltf::mesh::Mode::Triangles {
                        return Err(invalid("only triangle primitives are supported"));
                    }
                    let reader = p.reader(|_| Some(blob));
                    let positions: Vec<_> = reader
                        .read_positions()
                        .ok_or_else(|| invalid("missing positions"))?
                        .map(Vec3::from)
                        .collect();
                    let normals: Vec<_> = reader
                        .read_normals()
                        .map(|it| it.map(Vec3::from).collect())
                        .unwrap_or_else(|| vec![Vec3::Y; positions.len()]);
                    let uvs: Vec<_> = reader
                        .read_tex_coords(0)
                        .map(|it| it.into_f32().collect())
                        .unwrap_or_else(|| vec![[0.; 2]; positions.len()]);
                    let joints: Vec<_> = reader
                        .read_joints(0)
                        .map(|it| it.into_u16().collect())
                        .unwrap_or_else(|| vec![[0; 4]; positions.len()]);
                    let weights: Vec<_> = reader
                        .read_weights(0)
                        .map(|it| it.into_f32().collect())
                        .unwrap_or_else(|| vec![[1., 0., 0., 0.]; positions.len()]);
                    if [normals.len(), uvs.len(), joints.len(), weights.len()]
                        .iter()
                        .any(|&n| n != positions.len())
                    {
                        return Err(invalid("mismatched vertex attributes"));
                    }
                    let indices: Vec<_> = reader
                        .read_indices()
                        .map(|it| it.into_u32().collect())
                        .unwrap_or_else(|| (0..positions.len() as u32).collect());
                    if indices.iter().any(|&i| i as usize >= positions.len()) {
                        return Err(invalid("index outside vertex buffer"));
                    }
                    let skin = node.skin().map(|s| s.index());
                    if let Some(s) = skin {
                        if joints.iter().zip(&weights).any(|(js, ws)| {
                            js.iter()
                                .zip(ws)
                                .any(|(&j, &w)| w > 0. && j as usize >= skins[s].palette.len())
                        }) {
                            return Err(invalid("invalid skin joint"));
                        }
                    }
                    let bind = (0..positions.len())
                        .map(|i| BindVertex {
                            position: positions[i],
                            normal: normals[i],
                            uv: uvs[i],
                            joints: joints[i],
                            weights: weights[i],
                        })
                        .collect();
                    let morphs: Vec<_> = p
                        .morph_targets()
                        .zip(reader.read_morph_targets())
                        .map(|(target, (positions, normals, _))| {
                            (
                                morph_attribute(&mut morph_cache, target.positions(), positions),
                                morph_attribute(&mut morph_cache, target.normals(), normals),
                            )
                        })
                        .collect();
                    let morph_weights = node
                        .weights()
                        .or_else(|| mesh.weights())
                        .map(|w| w.to_vec())
                        .unwrap_or_else(|| vec![0.; morphs.len()]);
                    primitives.push(Primitive {
                        vertices: Vec::new(),
                        indices,
                        material: p.material().index().unwrap_or(default_material),
                        node: node.index(),
                        skin,
                        bind,
                        morphs,
                        weights: morph_weights,
                        mesh: mesh.index(),
                    });
                }
            }
        }
        if primitives.is_empty() {
            return Err(invalid("no renderable meshes"));
        }
        drop(morph_cache);
        let mut expressions = Vec::new();
        if legacy {
            for e in vrm["blendShapeMaster"]["blendShapeGroups"]
                .as_array()
                .into_iter()
                .flatten()
            {
                let name = e["presetName"]
                    .as_str()
                    .filter(|s| *s != "unknown")
                    .or(e["name"].as_str())
                    .unwrap_or("expression")
                    .to_owned();
                let binds = e["binds"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|b| {
                        Some((
                            idx(&b["mesh"])?,
                            idx(&b["index"])?,
                            number(&b["weight"], 0.) / 100.,
                        ))
                    })
                    .collect();
                expressions.push(Expression { name, binds });
            }
        } else {
            for kind in ["preset", "custom"] {
                if let Some(map) = vrm["expressions"][kind].as_object() {
                    for (name, e) in map {
                        let binds = e["morphTargetBinds"]
                            .as_array()
                            .into_iter()
                            .flatten()
                            .filter_map(|b| {
                                let n = idx(&b["node"])?;
                                let m = gltf.nodes().nth(n)?.mesh()?.index();
                                Some((m, idx(&b["index"])?, number(&b["weight"], 0.)))
                            })
                            .collect();
                        expressions.push(Expression {
                            name: name.clone(),
                            binds,
                        });
                    }
                }
            }
        }
        let sidecar = path.with_extension("pet.json");
        let settings: Value = if sidecar.is_file() {
            serde_json::from_slice(&std::fs::read(&sidecar)?)?
        } else {
            Value::Null
        };
        let yaw = number(&settings["camera"]["yaw"], 0.).to_radians()
            + if legacy { 0. } else { std::f32::consts::PI };
        let elevation = number(&settings["camera"]["elevation"], 0.)
            .clamp(-80., 80.)
            .to_radians();
        let mut clips = BTreeMap::new();
        for (name, bytes) in animation::BUILTIN_MOTIONS {
            clips.insert((*name).into(), Clip::load(bytes)?);
        }
        if let Some(motions) = settings["motions"].as_object() {
            for (name, file) in motions {
                if let Some(file) = file.as_str() {
                    let clip = Clip::load(&std::fs::read(
                        path.parent().unwrap_or(Path::new(".")).join(file),
                    )?)?;
                    clips.insert(name.clone(), clip);
                }
            }
        }
        let expression_names = expressions.iter().map(|e| e.name.clone()).collect();
        let mut motion_names = vec!["Idle".into()];
        motion_names.extend(clips.keys().filter(|name| name.as_str() != "Idle").cloned());
        let motion_profiles = clips
            .keys()
            .map(|name| {
                (
                    name.clone(),
                    MotionProfile::new(name, &settings["motion_settings"][name]),
                )
            })
            .collect();
        let mut model = Self {
            primitives,
            materials,
            textures,
            projected: Vec::new(),
            hit_projections: Vec::new(),
            active_morphs: Vec::new(),
            legacy,
            nodes,
            order,
            humanoid,
            skins,
            springs: Vec::new(),
            colliders: Vec::new(),
            motion_names,
            expression_names,
            clips,
            motion_profiles,
            transition: None,
            last_pose: Vec::new(),
            finished_action: false,
            active: Some("Idle".into()),
            time: 0.,
            elapsed: 0.,
            accumulator: 0.,
            view: Mat4::from_scale(Vec3::new(-1., 1., 1.))
                * Mat4::from_quat(Quat::from_rotation_x(-elevation) * Quat::from_rotation_y(yaw)),
            expressions,
            face: Face::new(&settings),
            blink: true,
            breath: true,
            drag: [0.; 2],
            mouth: 0.,
            desktop_position: None,
        };
        model.springs = physics::load(&json, &model.nodes, &mut model.colliders, legacy)?;
        model.evaluate_pose();
        model.prepare_hit_projections();
        model.skin();
        if let Some(name) = settings["default_motion"].as_str() {
            if !model.play_motion(name) {
                return Err(invalid("unknown default_motion"));
            }
        }
        tracing::info!(
            primitives = model.primitives.len(),
            vertices = model
                .primitives
                .iter()
                .map(|p| p.vertices.len())
                .sum::<usize>(),
            springs = model.springs.len(),
            colliders = model.colliders.len(),
            "VRM loaded (front-facing orthographic camera)"
        );
        Ok(model)
    }

    pub fn play_motion(&mut self, name: &str) -> bool {
        // Keep existing saved click/default mappings usable after replacing the demo.
        let name = if name == "SampleArm" { "Wave" } else { name };
        if !self.motion_names.iter().any(|s| s == name) {
            return false;
        }
        if self.active.as_deref() == Some(name)
            && self.motion_profiles.get(name).is_some_and(|p| p.looping)
        {
            return true;
        }
        let duration = self
            .motion_profiles
            .get(name)
            .map(|p| p.fade)
            .unwrap_or(0.55);
        self.transition = (!self.last_pose.is_empty()).then(|| Transition {
            from: self.last_pose.clone(),
            started: self.elapsed,
            duration,
        });
        self.active = Some(name.into());
        self.time = 0.;
        self.finished_action = false;
        true
    }
    pub fn active_motion(&self) -> Option<&str> {
        self.active.as_deref()
    }
    pub fn stop_motions(&mut self) {
        self.transition = Some(Transition {
            from: self.last_pose.clone(),
            started: self.elapsed,
            duration: 0.55,
        });
        self.active = None;
    }
    pub fn is_motion_finished(&self) -> bool {
        self.finished_action
            || self.active.is_none()
            || self
                .active
                .as_ref()
                .and_then(|n| self.clips.get(n))
                .is_some_and(|c| {
                    self.time >= c.duration
                        && !self
                            .active
                            .as_ref()
                            .and_then(|n| self.motion_profiles.get(n))
                            .is_some_and(|p| p.looping)
                })
    }
    pub fn play_expression(&mut self, name: &str) -> bool {
        let canonical = performance::canonical_expression(name);
        let Some(actual) = self
            .expression_names
            .iter()
            .find(|s| s.as_str() == name)
            .or_else(|| {
                self.expression_names
                    .iter()
                    .find(|s| performance::canonical_expression(s) == canonical)
            })
        else {
            return false;
        };
        self.face.explicit = Some(actual.clone());
        true
    }
    pub fn clear_expression(&mut self) {
        self.face.explicit = None;
    }
    pub fn active_expression_count(&self) -> usize {
        self.face.explicit_count()
    }
    pub fn set_drag(&mut self, x: f32, y: f32) {
        self.drag = [x.clamp(-1., 1.), y.clamp(-1., 1.)];
    }
    pub fn set_auto_blink(&mut self, v: bool) {
        self.blink = v;
    }
    pub fn set_auto_breath(&mut self, v: bool) {
        self.breath = v;
    }
    pub fn set_lip_sync(&mut self, open: f32, _form: f32) {
        self.mouth = open.clamp(0., 1.);
    }
    pub fn set_mouth_open(&mut self, v: f32) {
        self.set_lip_sync(v, 0.);
    }
    pub fn elapsed(&self) -> f32 {
        self.elapsed
    }
    /// Measures the VRM face mesh that owns facial expression morphs. VRM does
    /// not standardize facial-outline metadata, but expression morphs identify
    /// the face mesh in most avatars. If that is unavailable, estimate face
    /// height from geometry weighted to the humanoid head bone.
    pub fn face_height(&self) -> Option<f32> {
        let mut body_min = f32::INFINITY;
        let mut body_max = f32::NEG_INFINITY;
        for vertex in self.primitives.iter().flat_map(|p| &p.vertices) {
            let y = vertex.position[1];
            if y.is_finite() {
                body_min = body_min.min(y);
                body_max = body_max.max(y);
            }
        }
        let body_height = body_max - body_min;
        if !body_height.is_finite() || body_height <= 1e-4 {
            return None;
        }

        let expression_meshes: BTreeSet<_> = self
            .expressions
            .iter()
            .flat_map(|expression| expression.binds.iter().map(|(mesh, _, _)| *mesh))
            .collect();
        let mut face_mesh_bounds = BTreeMap::<usize, (f32, f32, usize)>::new();
        for primitive in &self.primitives {
            if !expression_meshes.contains(&primitive.mesh) {
                continue;
            }
            let bounds = face_mesh_bounds.entry(primitive.mesh).or_insert((
                f32::INFINITY,
                f32::NEG_INFINITY,
                0,
            ));
            for vertex in &primitive.vertices {
                let y = vertex.position[1];
                if y.is_finite() {
                    bounds.0 = bounds.0.min(y);
                    bounds.1 = bounds.1.max(y);
                    bounds.2 += 1;
                }
            }
        }
        if let Some((_, (min, max, _))) = face_mesh_bounds
            .into_iter()
            .filter(|(_, (_, _, count))| *count >= 8)
            .max_by_key(|(_, (_, _, count))| *count)
        {
            let height = max - min;
            if height.is_finite() && height > 1e-4 {
                return Some(height.clamp(body_height * 0.08, body_height * 0.28));
            }
        }

        let head = self.humanoid.get("head").copied()?;
        let mut head_y = Vec::new();
        for primitive in &self.primitives {
            let Some(skin_index) = primitive.skin else {
                continue;
            };
            let Some(skin) = self.skins.get(skin_index) else {
                continue;
            };
            for (bind, vertex) in primitive.bind.iter().zip(&primitive.vertices) {
                let y = vertex.position[1];
                if !y.is_finite() {
                    continue;
                }
                let head_weight: f32 = bind
                    .joints
                    .iter()
                    .zip(bind.weights)
                    .filter_map(|(&joint, weight)| {
                        (skin.joints.get(joint as usize) == Some(&head)).then_some(weight)
                    })
                    .sum();
                if head_weight >= 0.5 {
                    head_y.push(y);
                }
            }
        }
        if head_y.len() < 8 {
            return None;
        }
        head_y.sort_unstable_by(f32::total_cmp);
        let low = head_y.len() / 20;
        let high = (head_y.len() - 1) * 19 / 20;
        let estimate = (head_y[high] - head_y[low]) * 0.72;
        (estimate.is_finite() && estimate > 1e-4)
            .then_some(estimate.clamp(body_height * 0.08, body_height * 0.28))
    }
    pub fn spring_count(&self) -> usize {
        self.springs.len()
    }
    pub fn physics_displacement(&self) -> f32 {
        self.springs
            .iter()
            .map(|s| s.displacement(&self.nodes))
            .sum()
    }
    /// Screen translation excites the same simulated hair/clothing chains.
    pub fn set_desktop_position(&mut self, x: i32, y: i32, units_per_pixel: f32) {
        if let Some((old_x, old_y)) = self.desktop_position.replace((x, y)) {
            if (old_x, old_y) == (x, y) {
                return;
            }
            let delta = Vec3::new(
                (x as f32 - old_x as f32) * units_per_pixel,
                -(y as f32 - old_y as f32) * units_per_pixel,
                0.,
            )
            .clamp_length_max(0.2);
            let delta = self.view.inverse().transform_vector3(delta);
            for spring in &mut self.springs {
                spring.translate_inertia(delta, &self.nodes);
            }
        }
    }
    pub fn update(&mut self, dt: f32) -> bool {
        if !dt.is_finite() || dt < 0. {
            return false;
        }
        self.accumulator = (self.accumulator + dt.min(0.1)).min(0.1);
        while self.accumulator >= 1. / 120. {
            self.accumulator -= 1. / 120.;
            self.time += 1. / 120.
                * self
                    .active
                    .as_ref()
                    .and_then(|n| self.motion_profiles.get(n))
                    .map(|p| p.speed)
                    .unwrap_or(1.);
            self.elapsed += 1. / 120.;
            let done = self
                .active
                .as_ref()
                .and_then(|name| self.clips.get(name).zip(self.motion_profiles.get(name)))
                .is_some_and(|(clip, profile)| !profile.looping && self.time >= clip.duration);
            if done {
                self.play_motion("Idle");
                self.finished_action = true;
            }
            let ambient = self
                .active
                .as_ref()
                .and_then(|name| self.motion_profiles.get(name))
                .map(|p| (p.expression, p.strength))
                .unwrap_or(("relaxed", 0.08));
            self.face.update(
                1. / 120.,
                &self.expression_names,
                ambient,
                self.blink,
                self.mouth,
                self.drag,
            );
            self.evaluate_pose();
            physics::step(self, 1. / 120.);
        }
        self.skin();
        true
    }
    fn rotate_bone(&mut self, name: &str, q: Quat) {
        if let Some(&i) = self.humanoid.get(name) {
            self.nodes[i].pose.r = self.nodes[i].rest.r * q;
        }
    }
    fn evaluate_pose(&mut self) {
        for n in &mut self.nodes {
            n.pose = n.rest;
        }
        // A relaxed standing pose for clips that only animate a subset of bones.
        let sign = if self.legacy { -1. } else { 1. };
        self.rotate_bone("leftUpperArm", Quat::from_rotation_z(-sign * 1.15));
        self.rotate_bone("rightUpperArm", Quat::from_rotation_z(sign * 1.15));
        if self.breath
            && self
                .active
                .as_ref()
                .and_then(|name| self.clips.get(name))
                .is_none()
        {
            self.rotate_bone(
                "spine",
                Quat::from_rotation_z((self.elapsed * 1.7).sin() * 0.018),
            );
            self.rotate_bone(
                "chest",
                Quat::from_rotation_x((self.elapsed * 2.).sin() * 0.012),
            );
        }
        if let Some(clip) = self.active.as_ref().and_then(|n| self.clips.get(n)) {
            if self
                .active
                .as_ref()
                .and_then(|n| self.motion_profiles.get(n))
                .is_some_and(|p| p.looping)
            {
                clip.apply_looped(self.time, &mut self.nodes, &self.humanoid, self.legacy);
            } else {
                clip.apply(
                    self.time.min(clip.duration),
                    &mut self.nodes,
                    &self.humanoid,
                    self.legacy,
                );
            }
        }
        if let Some(transition) = &self.transition {
            let t = (self.elapsed - transition.started) / transition.duration;
            for (node, &from) in self.nodes.iter_mut().zip(&transition.from) {
                node.pose = blend_pose(from, node.pose, smoothstep(t));
            }
            if t >= 1. {
                self.transition = None;
            }
        }
        // Keep the animation-only pose for motion transitions. Tracking is a
        // separate overlay, so changing the pointer during a fade stays responsive.
        self.last_pose.clear();
        self.last_pose.extend(self.nodes.iter().map(|n| n.pose));
        update_world(&mut self.nodes, &self.order);
        if let Some(&head) = self.humanoid.get("head") {
            let drag = self.face.drag();
            // `view` includes a horizontal reflection. Rotation axes are axial
            // vectors, so that reflection reverses their sign. Convert screen
            // axes through the camera and animated parent to support both VRM
            // versions and models with non-identity bone rotations.
            let inverse_view = self.view.inverse();
            let yaw_axis = -inverse_view.transform_vector3(Vec3::Y).normalize();
            let pitch_axis = -inverse_view.transform_vector3(Vec3::X).normalize();
            // VRM head-bone forward motion is opposite to the screen-space drag
            // convention here; invert both tracking components after converting
            // the axes through the reflected camera.
            let world_delta = Quat::from_axis_angle(yaw_axis, -drag[0] * 0.50)
                * Quat::from_axis_angle(pitch_axis, drag[1] * 0.35);
            let parent = self.nodes[head]
                .parent
                .map(|p| self.nodes[p].world.to_scale_rotation_translation().1)
                .unwrap_or(Quat::IDENTITY);
            self.nodes[head].pose.r =
                (parent.inverse() * world_delta * parent * self.nodes[head].pose.r).normalize();
            update_subtree(&mut self.nodes, &self.order, head);
        }
    }
    fn skin(&mut self) {
        let mut morph_weights: BTreeMap<(usize, usize), f32> = BTreeMap::new();
        for e in &self.expressions {
            let weight = self.face.weight(&e.name);
            if weight > 0. {
                for &(mesh, target, w) in &e.binds {
                    *morph_weights.entry((mesh, target)).or_default() += w * weight;
                }
            }
        }
        for skin in &mut self.skins {
            for ((matrix, &joint), inverse) in
                skin.palette.iter_mut().zip(&skin.joints).zip(&skin.inverse)
            {
                *matrix = self.nodes[joint].world * *inverse;
            }
        }
        for p in &mut self.primitives {
            // Resolve and clamp each target once, rather than doing a map lookup
            // for every vertex and every (usually inactive) target.
            self.active_morphs.clear();
            for m in 0..p.morphs.len() {
                let weight = (p.weights.get(m).copied().unwrap_or(0.)
                    + morph_weights.get(&(p.mesh, m)).copied().unwrap_or(0.))
                .clamp(0., 1.);
                if weight != 0. {
                    self.active_morphs.push((m, weight));
                }
            }
            let skin = p.skin.map(|i| &self.skins[i]);
            let world = self.nodes[p.node].world;
            p.vertices.clear();
            for (i, b) in p.bind.iter().enumerate() {
                let mut position = b.position;
                let mut normal = b.normal;
                for &(m, weight) in &self.active_morphs {
                    let (positions, normals) = &p.morphs[m];
                    if let Some(dp) = positions.get(i) {
                        position += *dp * weight;
                    }
                    if let Some(dn) = normals.get(i) {
                        normal += *dn * weight;
                    }
                }
                let transform = skin.map_or(world, |s| s.transform(b, world));
                let position = self
                    .view
                    .transform_point3(transform.transform_point3(position));
                let normal = self
                    .view
                    .transform_vector3(transform.transform_vector3(normal))
                    .normalize_or_zero();
                p.vertices.push(Vertex {
                    position: position.to_array(),
                    normal: normal.to_array(),
                    uv: b.uv,
                });
            }
        }
        for (mesh, projection) in self.projected.iter_mut().zip(&self.hit_projections) {
            let primitive = &self.primitives[projection.primitive];
            let material = &self.materials[primitive.material];
            let angle = material.uv_rotation;
            let (sin, cos) = angle.sin_cos();
            let vertices = projection
                .sources
                .iter()
                .map(|&source| {
                    let vertex = primitive.vertices[source as usize];
                    let x = vertex.uv[0] * material.uv_scale[0];
                    let y = vertex.uv[1] * material.uv_scale[1];
                    Moc3DrawableVertex::new(
                        [vertex.position[0], vertex.position[1]],
                        [
                            x * cos - y * sin + material.uv_offset[0],
                            x * sin + y * cos + material.uv_offset[1],
                        ],
                    )
                })
                .collect();
            *mesh = Moc3DrawableMesh::from_parts(
                material.hit_texture as i32,
                0,
                1.,
                0.,
                vertices,
                mesh.indices().to_vec(),
                Vec::new(),
            );
        }
    }

    fn prepare_hit_projections(&mut self) {
        // Keep original triangle order and 60,000-index boundaries. Shared
        // vertices are projected once; the GPU still uses the original u32 mesh.
        self.projected.clear();
        self.hit_projections.clear();
        for (primitive, p) in self.primitives.iter().enumerate() {
            for chunk in p.indices.chunks(60_000) {
                let mut remap = HashMap::new();
                let mut sources = Vec::new();
                let indices = chunk
                    .iter()
                    .map(|&source| {
                        *remap.entry(source).or_insert_with(|| {
                            let index = sources.len() as u16;
                            sources.push(source);
                            index
                        })
                    })
                    .collect();
                self.projected.push(Moc3DrawableMesh::from_parts(
                    self.materials[p.material].hit_texture as i32,
                    0,
                    1.,
                    0.,
                    Vec::new(),
                    indices,
                    Vec::new(),
                ));
                self.hit_projections.push(HitProjection {
                    primitive,
                    sources: sources.into_boxed_slice(),
                });
            }
        }
    }
}
