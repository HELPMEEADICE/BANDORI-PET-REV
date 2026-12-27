use base64::{engine::general_purpose::STANDARD, Engine};
use image::{Rgb, RgbImage};
use pet_screen::Frame;

#[test]
fn binary_png_and_data_url_decode_to_the_same_pixels() {
    let rgb = RgbImage::from_fn(127, 89, |x, y| Rgb([x as u8, y as u8, 203]));
    let encoded = Frame::from_rgb(None, rgb.clone(), 1280)
        .unwrap()
        .encode()
        .unwrap();
    let url = encoded.data_url();
    let payload = url.strip_prefix("data:image/png;base64,").unwrap();
    assert_eq!(encoded.base64(), payload);
    assert_eq!(STANDARD.decode(payload).unwrap(), encoded.png);
    assert_eq!(
        image::load_from_memory(&encoded.png).unwrap().into_rgb8(),
        rgb
    );
}

#[test]
fn independent_concurrent_frames_keep_their_own_shape_and_color() {
    std::thread::scope(|scope| {
        for (w, h, expected) in [
            (3840, 2160, (1280, 720)),
            (1080, 1920, (720, 1280)),
            (4480, 1440, (1280, 411)),
        ] {
            scope.spawn(move || {
                let color = Rgb([(w / 20) as u8, (h / 20) as u8, 140]);
                let image = RgbImage::from_pixel(w, h, color);
                let encoded = Frame::from_rgb(None, image, 1280)
                    .unwrap()
                    .encode()
                    .unwrap();
                let decoded = image::load_from_memory(&encoded.png).unwrap().into_rgb8();
                assert_eq!(decoded.dimensions(), expected);
                assert_eq!(encoded.snapshot.output(), expected);
                assert_eq!(encoded.snapshot.original(), (w, h));
                assert!(decoded.pixels().all(|p| *p == color));
            });
        }
    });
}
