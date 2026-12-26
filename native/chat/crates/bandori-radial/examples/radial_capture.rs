//! Replay saved Qt input data. Assert the trajectory before comparing rasterization.
use bandori_radial::{
    animation::{Frame, SHOW},
    geometry::{offsets, Hit},
    render::{Item, Renderer},
};
use serde_json::Value;
use std::{env, fs, path::PathBuf};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let dir = PathBuf::from(env::args_os().nth(1).expect("directory with qt/*.json"));
    fs::create_dir_all(dir.join("native"))?;
    let mut renderer = Renderer::default();
    let mut pixels = vec![];
    for entry in fs::read_dir(dir.join("qt"))? {
        let path = entry?.path();
        if path.extension().is_none_or(|ext| ext != "json") {
            continue;
        }
        let saved: Value = serde_json::from_slice(&fs::read(&path)?)?;
        let case = &saved["case"];
        let items: Vec<Item> = serde_json::from_value(case["items"].clone())?;
        let mut locked = case["locked"].as_bool().unwrap_or_default();
        let hover = match case["hover"].as_u64().map(|n| n as usize) {
            Some(n) if n == items.len() => Hit::Center,
            Some(n) => Hit::Item(n),
            None => Hit::Outside,
        };
        let scale = case["scale"].as_f64().unwrap();
        let ms = case["ms"].as_f64().unwrap_or(SHOW);
        let offsets = offsets(items.len());
        let mut f = Frame::open(&offsets, SHOW);
        match case["phase"].as_str() {
            Some("open") => f = Frame::open(&offsets, ms),
            Some("close") => f = f.close(&offsets, ms),
            Some("lock") => {
                if f.lock(ms) {
                    locked = !locked
                }
            }
            _ => {}
        }
        assert_eq!(
            saved["positions"],
            serde_json::to_value(&f.positions)?,
            "{}",
            path.display()
        );
        assert_eq!(saved["locked"], locked);
        for (expected, actual) in [
            (&saved["opacity"], f.opacity),
            (&saved["center"][0], f.center_scale),
            (&saved["center"][1], f.center_opacity),
        ] {
            assert!(
                (expected.as_f64().unwrap() - actual).abs() < 1e-6,
                "{} {expected} != {actual}",
                path.display()
            );
        }
        renderer.paint(&items, &f, hover, locked, scale, &mut pixels);
        let side = (380. * scale).round() as u32;
        for pixel in pixels.chunks_exact_mut(4) {
            let alpha = pixel[3] as u32;
            if alpha != 0 {
                for c in &mut pixel[..3] {
                    *c = ((*c as u32 * 255 + alpha / 2) / alpha).min(255) as u8;
                }
            }
        }
        image::save_buffer(
            dir.join("native")
                .join(path.file_name().unwrap())
                .with_extension("png"),
            &pixels,
            side,
            side,
            image::ColorType::Rgba8,
        )?;
    }
    Ok(())
}
