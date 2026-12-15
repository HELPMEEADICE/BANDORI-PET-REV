//! Single atlas upload, shared fullscreen pipeline for presentation and readback.
use super::{Blit, Gpu, ModelGpu, RenderError, WgpuLive2dRenderer};
use neocari::assets::DecodedTexture;
use neocari::core::Matrix44;
use pet_pixel::Frame;

pub(super) struct PixelGpu {
    atlas: wgpu::TextureView,
    pipeline: Blit,
    binding: wgpu::BindGroup,
    format: wgpu::TextureFormat,
    frame: Frame,
    scale: f32,
}

impl PixelGpu {
    pub(super) fn draw(
        &self,
        gpu: &Gpu,
        pass: &mut wgpu::RenderPass<'_>,
        target: &wgpu::TextureView,
    ) {
        let texture = target.texture();
        let capture;
        let (pipeline, binding) = if texture.format() == self.format {
            (&self.pipeline, &self.binding)
        } else {
            // The desktop commonly uses BGRA, but screenshots use RGBA.
            let pipeline = Blit::new(&gpu.device, texture.format(), "fs_pixel");
            let binding = pipeline.bind_group(&gpu.device, &self.atlas);
            capture = (pipeline, binding);
            (&capture.0, &capture.1)
        };
        let f = self.frame;
        gpu.queue.write_buffer(
            &pipeline.options,
            0,
            bytemuck::cast_slice(&[
                f.x as f32,
                f.y as f32,
                f.width as f32,
                f.height as f32,
                texture.width() as f32,
                texture.height() as f32,
                self.scale,
                0.,
            ]),
        );
        pipeline.draw(pass, binding);
    }
}

impl ModelGpu {
    pub fn new_pixel(
        gpu: &Gpu,
        renderer: &WgpuLive2dRenderer,
        format: wgpu::TextureFormat,
        atlas: &DecodedTexture,
        frame: Frame,
    ) -> Result<ModelGpu, RenderError> {
        let device = &gpu.device;
        let limit = device.limits().max_texture_dimension_2d;
        if atlas.width() > limit || atlas.height() > limit {
            return Err(RenderError::Texture(format!(
                "pixel atlas exceeds device limit {limit}"
            )));
        }
        let texture = device.create_texture(&wgpu::TextureDescriptor {
            label: Some("bandori-pet.pixel.atlas"),
            size: wgpu::Extent3d {
                width: atlas.width(),
                height: atlas.height(),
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
            atlas.rgba(),
            wgpu::TexelCopyBufferLayout {
                offset: 0,
                bytes_per_row: Some(4 * atlas.width()),
                rows_per_image: None,
            },
            texture.size(),
        );
        let atlas = texture.create_view(&Default::default());
        let pipeline = Blit::new(device, format, "fs_pixel");
        let binding = pipeline.bind_group(device, &atlas);
        let mut model = ModelGpu::new(gpu, renderer, &[], &[], Matrix44::identity())?;
        model.pixel = Some(PixelGpu {
            atlas,
            pipeline,
            binding,
            format,
            frame,
            scale: 1.,
        });
        model.drawable_count = 1;
        Ok(model)
    }

    pub fn update_pixel(&mut self, frame: Frame, scale: f32) {
        if let Some(pixel) = &mut self.pixel {
            pixel.frame = frame;
            pixel.scale = scale;
        }
    }
}

pub fn render_pixel_preview(
    atlas: &DecodedTexture,
    frame: Frame,
    width: u32,
    height: u32,
) -> Result<Vec<u8>, RenderError> {
    let gpu = Gpu::new(true, None)?;
    let format = wgpu::TextureFormat::Rgba8Unorm;
    let renderer = WgpuLive2dRenderer::new(&gpu.device, format);
    let model = ModelGpu::new_pixel(&gpu, &renderer, format, atlas, frame)?;
    super::render_model_offscreen(&gpu, &renderer, &model, width, height, false)
}
