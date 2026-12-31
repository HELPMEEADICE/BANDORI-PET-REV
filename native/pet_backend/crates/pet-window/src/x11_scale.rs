//! Match winit's X11 DPI order: explicit factor, XSettings, resource database,
//! then the monitor's physical dimensions.
pub(super) fn from_monitor(pixels: [i32; 2], millimeters: [u32; 2]) -> f64 {
    let area = |[x, y]: [f64; 2]| x * y;
    let dots = area(pixels.map(f64::from));
    let size = area(millimeters.map(f64::from));
    if size <= 0. || dots <= 0. {
        return 1.;
    }
    let scale = ((dots / size).sqrt() * 25.4 / 96. * 12.).round() / 12.;
    if (1.0..=20.0).contains(&scale) {
        scale
    } else {
        1.
    }
}

pub(super) fn xsettings(bytes: &[u8]) -> Option<f64> {
    let little = match *bytes.first()? {
        b'l' | 0 => true,
        b'B' | 1 => false,
        _ => return None,
    };
    let read_int = |data: &[u8]| {
        let bytes = data.get(..4)?.try_into().ok()?;
        Some(if little {
            u32::from_le_bytes(bytes)
        } else {
            u32::from_be_bytes(bytes)
        })
    };
    let padded = |n: usize| n.checked_add(3).map(|n| n & !3);
    let count = read_int(bytes.get(8..)?)?;
    let mut fields = bytes.get(12..)?;
    for _ in 0..count {
        let kind = *fields.first()?;
        let length = fields.get(2..4)?.try_into().ok()?;
        let length = if little {
            u16::from_le_bytes(length)
        } else {
            u16::from_be_bytes(length)
        } as usize;
        let name = fields.get(4..4 + length)?;
        // Four-byte header, padded name, then a last-change serial.
        fields = fields.get(8 + padded(length)?..)?;
        if name == b"Xft/DPI" && kind == 0 {
            let scale = f64::from(read_int(fields)?) / (1024. * 96.);
            return (scale > 0. && scale <= 20.).then_some(scale);
        }
        let size = match kind {
            0 => 4,
            1 => padded(read_int(fields)? as usize)?.checked_add(4)?,
            2 => 8,
            _ => return None,
        };
        fields = fields.get(size..)?;
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xsettings_byte_order_padding_and_truncated_values() {
        for little in [true, false] {
            let num = |v: u32| {
                if little {
                    v.to_le_bytes()
                } else {
                    v.to_be_bytes()
                }
            };
            let mut data = [if little { b'l' } else { b'B' }, 0, 0, 0, 0, 0, 0, 0].to_vec();
            data.extend(num(2));
            data.extend(if little { [1, 0, 3, 0] } else { [1, 0, 0, 3] });
            data.extend(b"key\0");
            data.extend(num(0));
            data.extend(num(2));
            data.extend(b"hi\0\0");
            data.extend(if little { [0, 0, 7, 0] } else { [0, 0, 0, 7] });
            data.extend(b"Xft/DPI\0");
            data.extend(num(1));
            data.extend(num(144 * 1024));
            assert_eq!(xsettings(&data), Some(1.5));
            for len in 0..data.len() {
                assert_eq!(xsettings(&data[..len]), None);
            }
        }
    }

    #[test]
    fn randr_rounds_the_density_and_rejects_invalid_physical_sizes() {
        assert_eq!(from_monitor([3840, 2160], [508, 286]), 2.);
        assert_eq!(from_monitor([1920, 1080], [0, 286]), 1.);
        assert_eq!(from_monitor([1920, 1080], [1, 1]), 1.);
    }
}
