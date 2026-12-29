//! Depth-tested native wgpu VRM rendering on the existing transparent surface.
use crate::Gpu;
use neocari::core::Matrix44;
use pet_vrm::VrmModel;
use std::cell::RefCell;
use wgpu::util::DeviceExt;

struct Draw {
    vertex: wgpu::Buffer,
    index: wgpu::Buffer,
    count: u32,
    material: usize,
    depth: f32,
}
struct Material {
    group: wgpu::BindGroup,
    queue: i32,
    main_pipeline: usize,
    outline_pipeline: Option<usize>,
}

/// Material uniforms and blend state are shared by all variants. Only these
/// three attributes can change the pipeline for a given target format.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct PipelineKey {
    outline: bool,
    cull: Option<wgpu::Face>,
    depth_write: bool,
}

impl PipelineKey {
    fn main(material: &pet_vrm::Material) -> Self {
        Self {
            outline: false,
            cull: match material.cull.min(2) {
                1 => Some(wgpu::Face::Front),
                2 => Some(wgpu::Face::Back),
                _ => None,
            },
            depth_write: !material.transparent || material.depth_write,
        }
    }

    fn outline(material: &pet_vrm::Material) -> Option<Self> {
        (material.outline_mode > 0 && material.outline_width > 0.).then_some(Self {
            outline: true,
            cull: Some(wgpu::Face::Front),
            depth_write: material.depth_write,
        })
    }

    // At most six main and two outline variants, resolved once at load.
    fn index(self, keys: &mut Vec<Self>) -> usize {
        if let Some(i) = keys.iter().position(|key| *key == self) {
            return i;
        }
        keys.push(self);
        keys.len() - 1
    }

    fn build(
        self,
        device: &wgpu::Device,
        layout: &wgpu::PipelineLayout,
        shader: &wgpu::ShaderModule,
        format: wgpu::TextureFormat,
    ) -> wgpu::RenderPipeline {
        let vertex = if self.outline {
            "vs_outline"
        } else {
            "vs_main"
        };
        let fragment = match (self.outline, format.is_srgb()) {
            (false, false) => "fs_main",
            (false, true) => "fs_main_linear",
            (true, false) => "fs_outline",
            (true, true) => "fs_outline_linear",
        };
        device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("vrm.mtoon-pipeline"),
            layout: Some(layout),
            vertex: wgpu::VertexState {
                module: shader,
                entry_point: Some(vertex),
                compilation_options: Default::default(),
                buffers: &[Some(wgpu::VertexBufferLayout {
                    array_stride: size_of::<pet_vrm::Vertex>() as u64,
                    step_mode: wgpu::VertexStepMode::Vertex,
                    attributes: &wgpu::vertex_attr_array![0=>Float32x3,1=>Float32x3,2=>Float32x2],
                })],
            },
            fragment: Some(wgpu::FragmentState {
                module: shader,
                entry_point: Some(fragment),
                compilation_options: Default::default(),
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::PREMULTIPLIED_ALPHA_BLENDING),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState {
                cull_mode: self.cull,
                ..Default::default()
            },
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: Some(self.depth_write),
                depth_compare: Some(wgpu::CompareFunction::LessEqual),
                stencil: Default::default(),
                bias: Default::default(),
            }),
            multisample: Default::default(),
            multiview_mask: None,
            cache: None,
        })
    }
}

pub(crate) struct VrmGpu {
    draws: Vec<Draw>,
    draw_order: Vec<usize>,
    materials: Vec<Material>,
    camera: wgpu::Buffer,
    camera_group: wgpu::BindGroup,
    pipelines: Vec<wgpu::RenderPipeline>,
    capture_pipelines: Option<Vec<wgpu::RenderPipeline>>,
    depth: RefCell<Option<(u32, u32, wgpu::TextureView)>>,
}
impl VrmGpu {
    pub fn new(gpu: &Gpu, model: &VrmModel, matrix: Matrix44, format: wgpu::TextureFormat) -> Self {
        let device = &gpu.device;
        let uniform_entry = |binding, visibility| wgpu::BindGroupLayoutEntry {
            binding,
            visibility,
            ty: wgpu::BindingType::Buffer {
                ty: wgpu::BufferBindingType::Uniform,
                has_dynamic_offset: false,
                min_binding_size: None,
            },
            count: None,
        };
        let camera_layout = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("vrm.camera-layout"),
            entries: &[uniform_entry(0, wgpu::ShaderStages::VERTEX_FRAGMENT)],
        });
        let mut camera_data = matrix.as_slice().to_vec();
        camera_data.extend_from_slice(&[model.elapsed(), 1., 1., 0.05]);
        let camera = device.create_buffer_init(&wgpu::util::BufferInitDescriptor {
            label: Some("vrm.orthographic-camera"),
            contents: bytemuck::cast_slice(&camera_data),
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
        });
        let camera_group = device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("vrm.camera"),
            layout: &camera_layout,
            entries: &[wgpu::BindGroupEntry {
                binding: 0,
                resource: camera.as_entire_binding(),
            }],
        });
        let mut entries = Vec::new();
        for binding in 0..9 {
            entries.push(wgpu::BindGroupLayoutEntry {
                binding,
                visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                ty: wgpu::BindingType::Texture {
                    sample_type: wgpu::TextureSampleType::Float { filterable: true },
                    view_dimension: wgpu::TextureViewDimension::D2,
                    multisampled: false,
                },
                count: None,
            });
        }
        entries.push(wgpu::BindGroupLayoutEntry {
            binding: 9,
            visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
            ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Filtering),
            count: None,
        });
        entries.push(uniform_entry(10, wgpu::ShaderStages::VERTEX_FRAGMENT));
        let material_layout = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("vrm.mtoon-material-layout"),
            entries: &entries,
        });
        let mut textures = Vec::new();
        for texture in &model.textures {
            textures.push(upload_texture(
                gpu,
                texture.width(),
                texture.height(),
                texture.rgba(),
            ));
        }
        let white = upload_texture(gpu, 1, 1, &[255; 4]);
        let black = upload_texture(gpu, 1, 1, &[0, 0, 0, 255]);
        let normal = upload_texture(gpu, 1, 1, &[128, 128, 255, 255]);
        let sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("vrm.sampler"),
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            address_mode_u: wgpu::AddressMode::Repeat,
            address_mode_v: wgpu::AddressMode::Repeat,
            ..Default::default()
        });
        let mut keys = Vec::new();
        let materials: Vec<_> = model
            .materials
            .iter()
            .map(|m| {
                let data = m.uniform();
                let uniform = device.create_buffer_init(&wgpu::util::BufferInitDescriptor {
                    label: Some("vrm.material"),
                    contents: bytemuck::cast_slice(&data),
                    usage: wgpu::BufferUsages::UNIFORM,
                });
                let defaults = [
                    &white,
                    &white,
                    &normal,
                    &white,
                    &white,
                    &black,
                    &white,
                    &white,
                    if m.legacy { &white } else { &black },
                ];
                let mut entries: Vec<_> = m
                    .maps
                    .iter()
                    .enumerate()
                    .map(|(i, index)| wgpu::BindGroupEntry {
                        binding: i as u32,
                        resource: wgpu::BindingResource::TextureView(
                            index.and_then(|i| textures.get(i)).unwrap_or(defaults[i]),
                        ),
                    })
                    .collect();
                entries.push(wgpu::BindGroupEntry {
                    binding: 9,
                    resource: wgpu::BindingResource::Sampler(&sampler),
                });
                entries.push(wgpu::BindGroupEntry {
                    binding: 10,
                    resource: uniform.as_entire_binding(),
                });
                let group = device.create_bind_group(&wgpu::BindGroupDescriptor {
                    label: Some("vrm.mtoon-material"),
                    layout: &material_layout,
                    entries: &entries,
                });
                Material {
                    group,
                    main_pipeline: PipelineKey::main(m).index(&mut keys),
                    outline_pipeline: PipelineKey::outline(m).map(|key| key.index(&mut keys)),
                    queue: m.queue,
                }
            })
            .collect();
        let layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("vrm.pipeline-layout"),
            bind_group_layouts: &[Some(&camera_layout), Some(&material_layout)],
            immediate_size: 0,
        });
        let shader = device.create_shader_module(wgpu::ShaderModuleDescriptor {
            label: Some("vrm.toon"),
            source: wgpu::ShaderSource::Wgsl(include_str!("../shaders/vrm.wgsl").into()),
        });
        let make_pipelines = |format| {
            keys.iter()
                .map(|key| key.build(device, &layout, &shader, format))
                .collect()
        };
        let draws: Vec<_> = model
            .primitives
            .iter()
            .map(|p| Draw {
                vertex: device.create_buffer_init(&wgpu::util::BufferInitDescriptor {
                    label: Some("vrm.skinned-vertices"),
                    contents: bytemuck::cast_slice(&p.vertices),
                    usage: wgpu::BufferUsages::VERTEX | wgpu::BufferUsages::COPY_DST,
                }),
                index: device.create_buffer_init(&wgpu::util::BufferInitDescriptor {
                    label: Some("vrm.indices"),
                    contents: bytemuck::cast_slice(&p.indices),
                    usage: wgpu::BufferUsages::INDEX,
                }),
                count: p.indices.len() as u32,
                material: p.material,
                depth: average_depth(p),
            })
            .collect();
        let mut draw_order: Vec<_> = (0..draws.len()).collect();
        sort_draw_order(&mut draw_order, |i| {
            (materials[draws[i].material].queue, draws[i].depth)
        });
        Self {
            draws,
            draw_order,
            materials,
            camera,
            camera_group,
            pipelines: make_pipelines(format),
            capture_pipelines: (format != wgpu::TextureFormat::Rgba8Unorm)
                .then(|| make_pipelines(wgpu::TextureFormat::Rgba8Unorm)),
            depth: RefCell::new(None),
        }
    }
    pub fn update(&mut self, gpu: &Gpu, model: &VrmModel) {
        gpu.queue
            .write_buffer(&self.camera, 64, bytemuck::bytes_of(&model.elapsed()));
        for (draw, p) in self.draws.iter_mut().zip(&model.primitives) {
            gpu.queue
                .write_buffer(&draw.vertex, 0, bytemuck::cast_slice(&p.vertices));
            draw.depth = average_depth(p);
        }
        sort_draw_order(&mut self.draw_order, |i| {
            let draw = &self.draws[i];
            (self.materials[draw.material].queue, draw.depth)
        });
    }
    pub fn set_matrix(&self, gpu: &Gpu, matrix: Matrix44) {
        gpu.queue
            .write_buffer(&self.camera, 0, bytemuck::cast_slice(matrix.as_slice()));
    }
    pub fn count(&self) -> usize {
        self.draws.len()
    }
    pub fn encode(
        &self,
        gpu: &Gpu,
        encoder: &mut wgpu::CommandEncoder,
        view: &wgpu::TextureView,
        width: u32,
        height: u32,
        capture: bool,
    ) {
        let mut depth = self.depth.borrow_mut();
        if depth.as_ref().is_none_or(|d| d.0 != width || d.1 != height) {
            gpu.queue.write_buffer(
                &self.camera,
                68,
                bytemuck::cast_slice(&[width as f32, height as f32]),
            );
            let texture = gpu.device.create_texture(&wgpu::TextureDescriptor {
                label: Some("vrm.depth"),
                size: wgpu::Extent3d {
                    width,
                    height,
                    depth_or_array_layers: 1,
                },
                mip_level_count: 1,
                sample_count: 1,
                dimension: wgpu::TextureDimension::D2,
                format: wgpu::TextureFormat::Depth32Float,
                usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
                view_formats: &[],
            });
            *depth = Some((width, height, texture.create_view(&Default::default())));
        }
        let mut pass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
            label: Some("vrm.depth-pass"),
            color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                view,
                depth_slice: None,
                resolve_target: None,
                ops: wgpu::Operations {
                    load: wgpu::LoadOp::Clear(wgpu::Color::TRANSPARENT),
                    store: wgpu::StoreOp::Store,
                },
            })],
            depth_stencil_attachment: Some(wgpu::RenderPassDepthStencilAttachment {
                view: &depth.as_ref().unwrap().2,
                depth_ops: Some(wgpu::Operations {
                    load: wgpu::LoadOp::Clear(1.),
                    store: wgpu::StoreOp::Discard,
                }),
                stencil_ops: None,
            }),
            timestamp_writes: None,
            occlusion_query_set: None,
            multiview_mask: None,
        });
        let pipelines = if capture {
            self.capture_pipelines.as_ref().unwrap_or(&self.pipelines)
        } else {
            &self.pipelines
        };
        pass.set_bind_group(0, &self.camera_group, &[]);
        for &i in &self.draw_order {
            let draw = &self.draws[i];
            let material = &self.materials[draw.material];
            pass.set_bind_group(1, &material.group, &[]);
            pass.set_vertex_buffer(0, draw.vertex.slice(..));
            pass.set_index_buffer(draw.index.slice(..), wgpu::IndexFormat::Uint32);
            if let Some(outline) = material.outline_pipeline {
                pass.set_pipeline(&pipelines[outline]);
                pass.draw_indexed(0..draw.count, 0, 0..1);
            }
            pass.set_pipeline(&pipelines[material.main_pipeline]);
            pass.draw_indexed(0..draw.count, 0, 0..1);
        }
    }
}

fn sort_draw_order(order: &mut [usize], key: impl Fn(usize) -> (i32, f32)) {
    // The index tie-breaker preserves the old stable sort's original mesh order,
    // even when the previous frame left the reusable buffer in another order.
    // Unstable sort uses no temporary heap allocation.
    order.sort_unstable_by(|&a, &b| {
        let (queue_a, depth_a) = key(a);
        let (queue_b, depth_b) = key(b);
        queue_a
            .cmp(&queue_b)
            .then_with(|| depth_b.total_cmp(&depth_a))
            .then_with(|| a.cmp(&b))
    });
}

fn average_depth(p: &pet_vrm::Primitive) -> f32 {
    p.vertices.iter().map(|v| v.position[2]).sum::<f32>() / p.vertices.len().max(1) as f32
}
fn upload_texture(gpu: &Gpu, width: u32, height: u32, rgba: &[u8]) -> wgpu::TextureView {
    let texture = gpu.device.create_texture(&wgpu::TextureDescriptor {
        label: Some("vrm.texture"),
        size: wgpu::Extent3d {
            width,
            height,
            depth_or_array_layers: 1,
        },
        mip_level_count: 1,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: wgpu::TextureFormat::Rgba8Unorm,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });
    gpu.queue.write_texture(
        texture.as_image_copy(),
        rgba,
        wgpu::TexelCopyBufferLayout {
            offset: 0,
            bytes_per_row: Some(width * 4),
            rows_per_image: Some(height),
        },
        texture.size(),
    );
    texture.create_view(&Default::default())
}

#[cfg(test)]
mod tests {
    use super::{sort_draw_order, PipelineKey};

    #[test]
    fn pipeline_keys_share_identical_state_and_preserve_outline_culling() {
        let mut keys = Vec::new();
        let mut material = pet_vrm::Material::default();
        assert!(PipelineKey::outline(&material).is_none());
        material.outline_mode = 1;
        material.outline_width = 0.1;
        for cull in 0..3 {
            material.cull = cull;
            for depth_write in [true, false] {
                material.depth_write = depth_write;
                material.transparent = false;
                let opaque = PipelineKey::main(&material).index(&mut keys);
                material.transparent = true;
                let alpha = PipelineKey::main(&material).index(&mut keys);
                assert_eq!(opaque == alpha, depth_write);
                let outline = PipelineKey::outline(&material).unwrap();
                assert_eq!(outline.cull, Some(wgpu::Face::Front));
                assert_eq!(outline.depth_write, depth_write);
                assert_ne!(outline.index(&mut keys), alpha);
            }
        }
        assert_eq!(keys.len(), 8);
    }

    #[test]
    fn reused_draw_order_matches_stable_sort_after_depth_changes() {
        let mut order: Vec<_> = (0..100).rev().collect();
        let allocation = order.as_ptr();
        for frame in 0..10 {
            let key = |i: usize| ((i % 3) as i32, ((i + frame) % 7) as f32);
            let mut expected: Vec<_> = (0..100).collect();
            expected.sort_by(|&a, &b| {
                let (qa, da) = key(a);
                let (qb, db) = key(b);
                qa.cmp(&qb).then_with(|| db.total_cmp(&da))
            });
            sort_draw_order(&mut order, key);
            assert_eq!(order, expected);
            assert_eq!(order.as_ptr(), allocation);
        }
    }
}
