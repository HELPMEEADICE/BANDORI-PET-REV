use pet_screen::{output_size, Bounds, Error, Layout, Monitor, Snapshot};

fn layout(bounds: Bounds) -> Layout {
    Layout {
        bounds,
        monitors: vec![],
    }
}

#[test]
fn limits_and_overflow() {
    for size in [(0, 10), (10, 0), (u32::MAX, u32::MAX), (8000, 8001)] {
        assert_eq!(
            output_size(size.0, size.1, 1280),
            Err(Error::InvalidDimensions)
        );
    }
    assert!(Bounds {
        left: i32::MAX,
        top: 0,
        width: 1,
        height: 1
    }
    .checked()
    .is_err());
    assert_eq!(output_size(1, 64_000_000, 0), Ok((1, 640)));
    assert_eq!(
        Snapshot::new(None, (1, 64_000_000), 640),
        Err(Error::InvalidDimensions)
    );
    assert_eq!(output_size(1080, 1920, 1280), Ok((720, 1280)));
    assert_eq!(output_size(3840, 2160, u32::MAX), Ok((1920, 1080)));
    assert_eq!(output_size(4480, 1440, 1280), Ok((1280, 411)));
    assert_eq!(output_size(400, 370, 1280), Ok((400, 370)));
}

#[test]
fn corners_and_invalid_coordinates() {
    let l = layout(Bounds {
        left: -1600,
        top: -900,
        width: 3200,
        height: 1800,
    });
    let s = Snapshot::new(Some(l.clone()), (3200, 1800), 1280).unwrap();
    for (x, y, a, b) in [
        (0, 0, -1600, -900),
        (1279, 719, 1599, 899),
        (0, 719, -1600, 899),
        (1279, 0, 1599, -900),
    ] {
        assert_eq!(s.map(x, y, &l), Ok((a, b)));
        assert!(l.bounds.corner(a, b));
    }
    for (x, y) in [(-1, 0), (0, -1), (1280, 0), (0, 720), (i32::MAX, i32::MIN)] {
        assert_eq!(s.map(x, y, &l), Err(Error::InvalidCoordinates));
    }
    let small = Snapshot::new(Some(l.clone()), (1, 1), 1280).unwrap();
    assert_eq!(small.map(0, 0, &l), Ok((-1600, -900)));
    let unknown = Snapshot::new(None, (3, 3), 1280).unwrap();
    assert_eq!(unknown.map(1, 1, &l), Err(Error::DesktopChanged));
}

#[test]
fn both_half_ties_and_unscaled_negative_origins() {
    let l = layout(Bounds {
        left: -3,
        top: -2,
        width: 6,
        height: 8,
    });
    let s = Snapshot::new(Some(l.clone()), (3, 3), 640).unwrap();
    assert_eq!(s.map(1, 1, &l), Ok((-1, 2)));
    let s = Snapshot::new(Some(l.clone()), (6, 8), 640).unwrap();
    assert_eq!(s.map(0, 0, &l), Ok((-3, -2)));
}

#[test]
fn mixed_scale_and_rotation_invalidate_even_when_extent_does_not_change() {
    let mut l = layout(Bounds {
        left: -1080,
        top: -200,
        width: 3000,
        height: 1920,
    });
    l.monitors = vec![
        Monitor {
            id: "A".into(),
            bounds: Bounds {
                left: -1080,
                top: -200,
                width: 1080,
                height: 1920,
            },
            primary: false,
            scale: 1250,
            rotation: 90,
        },
        Monitor {
            id: "B".into(),
            bounds: Bounds::pixels(1920, 1080).unwrap(),
            primary: true,
            scale: 1500,
            rotation: 0,
        },
    ];
    let s = Snapshot::new(Some(l.clone()), (3000, 1920), 1500).unwrap();
    assert_eq!(s.map(0, 0, &l), Ok((-1080, -200)));
    assert_eq!(s.map(1499, 959, &l), Err(Error::InvalidCoordinates)); // gap
    assert_eq!(s.map(750, 480, &l), Ok((421, 761)));
    for field in 0..5 {
        let mut changed = l.clone();
        match field {
            0 => changed.monitors[0].rotation = 270,
            1 => changed.monitors[1].scale = 1000,
            2 => changed.monitors[0].primary = true,
            3 => changed.bounds.left += 1,
            _ => changed.monitors.push(Monitor {
                id: "C".into(),
                ..l.monitors[0].clone()
            }),
        }
        assert_eq!(s.map(0, 0, &changed), Err(Error::DesktopChanged));
    }
}
