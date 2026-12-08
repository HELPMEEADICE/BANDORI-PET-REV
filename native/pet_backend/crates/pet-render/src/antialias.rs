use smaa::{SmaaMode, SmaaTarget};

use super::{begin_color_pass, Blit, Gpu};

/// SMAA 1x for a premultiplied model image, with coverage included in edge detection.
pub(super) struct Smaa {
    target: SmaaTarget,
    encode: Blit,
    decode: Blit,
    scene_input: wgpu::BindGroup,
    resolved_view: wgpu::TextureView,
    resolved_input: wgpu::BindGroup,
}

// Encoding adds alpha to RGB, which can exceed the range of an 8-bit UNORM target.
const SMAA_FORMAT: wgpu::TextureFormat = wgpu::TextureFormat::Rgba16Float;

impl Smaa {
    pub(super) fn new(gpu: &Gpu, scene: &wgpu::TextureView) -> Self {
        let size = scene.texture().size();
        let target = SmaaTarget::new(
            &gpu.device,
            &gpu.queue,
            size.width,
            size.height,
            SMAA_FORMAT,
            SmaaMode::Smaa1X,
        );
        let encode = Blit::new(&gpu.device, SMAA_FORMAT, "fs_smaa_encode");
        let decode = Blit::new(&gpu.device, scene.texture().format(), "fs_smaa_decode");
        let resolved_view = Self::resolved_view(&gpu.device, size);
        let scene_input = encode.bind_group(&gpu.device, scene);
        let resolved_input = decode.bind_group(&gpu.device, &resolved_view);
        Self {
            target,
            encode,
            decode,
            scene_input,
            resolved_view,
            resolved_input,
        }
    }

    pub(super) fn resize(&mut self, device: &wgpu::Device, scene: &wgpu::TextureView) {
        let size = scene.texture().size();
        self.target.resize(device, size.width, size.height);
        self.scene_input = self.encode.bind_group(device, scene);
        self.resolved_view = Self::resolved_view(device, size);
        self.resolved_input = self.decode.bind_group(device, &self.resolved_view);
    }

    pub(super) fn resolve(&mut self, gpu: &Gpu, mut encoder: wgpu::CommandEncoder) {
        let frame = self
            .target
            .start_frame(&gpu.device, &gpu.queue, &self.resolved_view);
        {
            let mut pass = begin_color_pass(&mut encoder, "bandori-pet.smaa.encode", &frame);
            self.encode.draw(&mut pass, &self.scene_input);
        }
        // The SMAA crate submits its own passes, so submit the encoded model first.
        gpu.queue.submit([encoder.finish()]);
        frame.resolve();
    }

    pub(super) fn draw(&self, pass: &mut wgpu::RenderPass<'_>) {
        self.decode.draw(pass, &self.resolved_input);
    }

    fn resolved_view(device: &wgpu::Device, size: wgpu::Extent3d) -> wgpu::TextureView {
        device
            .create_texture(&wgpu::TextureDescriptor {
                label: Some("bandori-pet.smaa.resolved"),
                size,
                mip_level_count: 1,
                sample_count: 1,
                dimension: wgpu::TextureDimension::D2,
                format: SMAA_FORMAT,
                usage: wgpu::TextureUsages::RENDER_ATTACHMENT
                    | wgpu::TextureUsages::TEXTURE_BINDING,
                view_formats: &[],
            })
            .create_view(&Default::default())
    }
}
