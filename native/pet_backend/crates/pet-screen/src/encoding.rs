use crate::{Error, Frame, Result, Snapshot};
use base64::{engine::general_purpose::STANDARD, Engine};
use fast_image_resize::{
    images::{Image, ImageRef},
    FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer,
};

pub struct Prepared {
    rgb: Vec<u8>,
    snapshot: Snapshot,
}

pub struct Encoded {
    pub png: Vec<u8>,
    pub snapshot: Snapshot,
}

impl Frame {
    pub fn resize(self) -> Result<Prepared> {
        let (w, h) = self.snapshot.original();
        let (width, height) = self.snapshot.output();
        let rgb = if (w, h) == (width, height) {
            self.pixels.into_raw()
        } else {
            let src = ImageRef::new(w, h, self.pixels.as_raw(), PixelType::U8x3)
                .map_err(|_| Error::InvalidDimensions)?;
            let mut dst = Image::new(width, height, PixelType::U8x3);
            // Bicubic, like the previous Pillow RGB path. Borrow the source
            // and release it before starting PNG compression.
            let options =
                ResizeOptions::new().resize_alg(ResizeAlg::Convolution(FilterType::CatmullRom));
            Resizer::new()
                .resize(&src, &mut dst, &options)
                .map_err(|_| Error::EncodingFailed)?;
            dst.into_vec()
        };
        Ok(Prepared {
            rgb,
            snapshot: self.snapshot,
        })
    }

    pub fn encode(self) -> Result<Encoded> {
        self.resize()?.png()
    }
}

impl Prepared {
    pub fn png(self) -> Result<Encoded> {
        let mut png = Vec::new();
        let (w, h) = self.snapshot.output();
        let mut encoder = png::Encoder::new(&mut png, w, h);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        // Horizontal differences compress repeated UI patterns without the
        // cost of trying every row filter or the payload growth of Fast.
        encoder.set_filter(png::Filter::Sub);
        encoder.set_deflate_compression(png::DeflateCompression::Level(4));
        let mut writer = encoder.write_header().map_err(|_| Error::EncodingFailed)?;
        writer
            .write_image_data(&self.rgb)
            .map_err(|_| Error::EncodingFailed)?;
        writer.finish().map_err(|_| Error::EncodingFailed)?;
        Ok(Encoded {
            png,
            snapshot: self.snapshot,
        })
    }
}

impl Encoded {
    pub fn base64(&self) -> String {
        STANDARD.encode(&self.png)
    }

    pub fn data_url(&self) -> String {
        const PREFIX: &str = "data:image/png;base64,";
        let mut url = String::with_capacity(PREFIX.len() + self.png.len().div_ceil(3) * 4);
        url.push_str(PREFIX);
        STANDARD.encode_string(&self.png, &mut url);
        url
    }
}
