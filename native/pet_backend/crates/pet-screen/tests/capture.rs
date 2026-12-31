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
fn guarded_capture_rechecks_before_grab_and_discards_revoked_pixels() {
    let mut device = Device {
        calls: Cell::new(0),
        error: None,
        unplugged: false,
    };
    let phases = Cell::new(0);
    let frame = Frame::capture_guarded(
        &device,
        1280,
        || {
            assert_eq!(phases.get(), device.calls.get());
            phases.set(phases.get() + 1);
            Ok(())
        },
        |_| "screen unavailable",
    )
    .unwrap();
    assert_eq!(phases.get(), 2);
    assert_eq!(frame.snapshot().original(), (192, 128));
    for before in [true, false] {
        device.calls.set(0);
        let denied = Frame::capture_guarded(
            &device,
            1280,
            || {
                if before || device.calls.get() > 0 {
                    Err("revoked")
                } else {
                    Ok(())
                }
            },
            |_| "screen unavailable",
        );
        assert!(matches!(denied, Err("revoked")));
        assert_eq!(device.calls.get(), usize::from(!before));
    }
    device.calls.set(0);
    device.error = Some(Error::CaptureUnavailable);
    let failed = Frame::capture_guarded(&device, 1280, || Ok(()), |error| error.to_string());
    assert_eq!(failed.err().as_deref(), Some("Screen capture unavailable"));
    assert_eq!(device.calls.get(), 1);
}

#[test]
fn missing_display_can_use_positive_metadata_but_never_an_input_layout() {
    struct Display(Option<Bounds>);
    impl Backend for Display {
        fn layout(&self) -> Result<Option<Layout>> {
            self.0
                .map(|bounds| {
                    Some(Layout {
                        bounds,
                        monitors: vec![],
                    })
                })
                .ok_or(Error::CaptureUnavailable)
        }
        fn grab(&self, _: Option<&Layout>) -> Result<RgbImage> {
            panic!("metadata lookup acquired pixels");
        }
    }
    let offline = Display(None);
    assert_eq!(offline.display_bounds(Some((0, 25))), Bounds::pixels(1, 25));
    assert_eq!(offline.display_bounds(None), Err(Error::CaptureUnavailable));
    assert_eq!(offline.current(), Err(Error::CaptureUnavailable));
    let bounds = Bounds {
        left: -1920,
        top: -900,
        width: 3840,
        height: 1980,
    };
    assert_eq!(
        Display(Some(bounds)).display_bounds(Some((5, 6))),
        Ok(bounds)
    );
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
