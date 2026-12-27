use image::RgbImage;
use pet_screen::{Backend, Bounds, Error, Frame, Layout, Result};
use std::cell::Cell;

struct Device {
    calls: Cell<usize>,
    error: Option<Error>,
    unplugged: bool,
}

impl Backend for Device {
    fn layout(&self) -> Result<Option<Layout>> {
        let mut bounds = Bounds::pixels(96, 64)?;
        if self.unplugged && self.calls.get() > 0 {
            bounds.left = -96;
        }
        Ok(Some(Layout {
            bounds,
            monitors: vec![],
        }))
    }
    fn grab(&self, _: Option<&Layout>) -> Result<RgbImage> {
        self.calls.set(self.calls.get() + 1);
        if let Some(error) = self.error {
            return Err(error);
        }
        Ok(RgbImage::new(192, 128))
    }
}

#[test]
fn permission_errors_are_final_and_a_changed_layout_discards_the_frame() {
    let mut device = Device {
        calls: Cell::new(0),
        error: None,
        unplugged: true,
    };
    assert!(matches!(
        Frame::capture(&device, 1280),
        Err(Error::DesktopChanged)
    ));
    for error in [
        Error::PermissionDenied,
        Error::CaptureUnavailable,
        Error::UnsupportedPlatform,
    ] {
        device.calls.set(0);
        device.error = Some(error);
        assert!(matches!(Frame::capture(&device,1280),Err(e) if e==error));
        assert_eq!(device.calls.get(), 1);
    }
}

#[test]
fn retina_uses_logical_bounds_and_preserves_physical_dimensions() {
    let device = Device {
        calls: Cell::new(0),
        error: None,
        unplugged: false,
    };
    let frame = Frame::capture(&device, 1280).unwrap();
    let snapshot = frame.snapshot();
    assert_eq!(snapshot.original(), (192, 128));
    assert_eq!(
        snapshot.map(191, 127, &device.current().unwrap()),
        Ok((95, 63))
    );
}
