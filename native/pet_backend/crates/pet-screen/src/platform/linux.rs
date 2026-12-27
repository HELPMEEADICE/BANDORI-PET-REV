//! X11 uses the root window's pixel coordinates. Never treat an XWayland
//! root as the desktop or use it to work around compositor permissions.
use crate::{Bounds, Error, Layout, Monitor, Result, Scope};
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, RgbImage};
use std::{
    env,
    ffi::OsStr,
    fs::{File, Permissions},
    io::BufReader,
    os::unix::fs::PermissionsExt,
    path::Path,
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use x11rb::{
    connection::{Connection, RequestConnection},
    protocol::{
        randr::{self, ConnectionExt as _, Rotation, SetConfig},
        xproto::{ConnectionExt as _, ImageFormat as XImageFormat, ImageOrder},
    },
    rust_connection::RustConnection,
};

fn wayland() -> bool {
    env::var_os("WAYLAND_DISPLAY").is_some()
        || env::var_os("WAYLAND_SOCKET").is_some()
        || env::var("XDG_SESSION_TYPE").is_ok_and(|s| s.eq_ignore_ascii_case("wayland"))
}

fn local_display(display: &str) -> Result<String> {
    let address = display
        .strip_prefix(':')
        .or_else(|| display.strip_prefix("unix:"))
        .ok_or(Error::UnsupportedPlatform)?;
    let (number, screen) = address.split_once('.').unwrap_or((address, "0"));
    let number = number
        .parse::<u16>()
        .map_err(|_| Error::CaptureUnavailable)?;
    let screen = screen
        .parse::<u16>()
        .map_err(|_| Error::CaptureUnavailable)?;
    // An explicit transport prevents x11rb from retrying over TCP.
    Ok(format!("unix/:{number}.{screen}"))
}

/// Shared local connection policy for reading the root and applying XTEST input.
pub fn local_x11() -> Result<(RustConnection, usize)> {
    if wayland() {
        return Err(Error::UnsupportedPlatform);
    }
    let display = local_display(&env::var("DISPLAY").map_err(|_| Error::CaptureUnavailable)?)?;
    x11rb::connect(Some(&display)).map_err(|_| Error::CaptureUnavailable)
}

fn unavailable<T>(_: T) -> Error {
    Error::CaptureUnavailable
}

pub(crate) fn layout(scope: Scope) -> Result<Option<Layout>> {
    if scope == Scope::Python && wayland() {
        // The compositor helper supplies a bitmap, not a trustworthy input layout.
        return Ok(None);
    }
    let (c, i) = local_x11()?;
    let screen = &c.setup().roots[i];
    let bounds = Bounds::pixels(
        screen.width_in_pixels.into(),
        screen.height_in_pixels.into(),
    )?;
    let mut monitors = monitors(&c, screen.root)?;
    if monitors.is_empty() {
        monitors.push(Monitor {
            id: screen.root.to_string(),
            bounds,
            primary: true,
            scale: 1000,
            rotation: 0,
        });
    }
    Ok(Some(Layout { bounds, monitors }))
}

fn monitors(c: &RustConnection, root: u32) -> Result<Vec<Monitor>> {
    let mut monitors = Vec::new();
    if c.extension_information(randr::X11_EXTENSION_NAME)
        .map_err(unavailable)?
        .is_none()
    {
        return Ok(monitors);
    }
    let reply = c
        .randr_query_version(1, 3)
        .map_err(unavailable)?
        .reply()
        .map_err(unavailable)?;
    let version = (reply.major_version, reply.minor_version);
    let (crtcs, timestamp, primary) = if version >= (1, 3) {
        let resources = c
            .randr_get_screen_resources_current(root)
            .map_err(unavailable)?
            .reply()
            .map_err(unavailable)?;
        let primary = c
            .randr_get_output_primary(root)
            .map_err(unavailable)?
            .reply()
            .map_err(unavailable)?;
        (resources.crtcs, resources.config_timestamp, primary.output)
    } else if version == (1, 2) {
        let resources = c
            .randr_get_screen_resources(root)
            .map_err(unavailable)?
            .reply()
            .map_err(unavailable)?;
        (resources.crtcs, resources.config_timestamp, 0)
    } else {
        return Ok(monitors);
    };
    for crtc in crtcs {
        let info = c
            .randr_get_crtc_info(crtc, timestamp)
            .map_err(unavailable)?
            .reply()
            .map_err(unavailable)?;
        if info.status != SetConfig::SUCCESS {
            return Err(Error::DesktopChanged);
        }
        if info.mode == 0 {
            continue;
        }
        let bounds = Bounds {
            left: info.x.into(),
            top: info.y.into(),
            width: info.width.into(),
            height: info.height.into(),
        }
        .checked()?;
        let rotation = match info.rotation & Rotation::from(0x0fu16) {
            Rotation::ROTATE90 => 90,
            Rotation::ROTATE180 => 180,
            Rotation::ROTATE270 => 270,
            _ => 0,
        };
        for output in info.outputs {
            monitors.push(Monitor {
                id: format!("{root}:{output}:{timestamp}"),
                bounds,
                primary: output == primary,
                // XTEST and GetImage both use the server's pixels regardless of UI DPI.
                scale: 1000,
                rotation,
            });
        }
    }
    Ok(monitors)
}

pub(crate) fn grab(scope: Scope, layout: Option<&Layout>) -> Result<RgbImage> {
    if scope == Scope::Python && layout.is_none() && wayland() {
        let path = env::var_os("PATH").ok_or(Error::CaptureUnavailable)?;
        let runtime = env::var_os("XDG_RUNTIME_DIR").ok_or(Error::CaptureUnavailable)?;
        return wayland_image(&path, Path::new(&runtime));
    }
    let b = layout.ok_or(Error::DesktopChanged)?.bounds.checked()?;
    let (c, i) = local_x11()?;
    let setup = c.setup();
    let screen = &setup.roots[i];
    if (b.width, b.height)
        != (
            screen.width_in_pixels.into(),
            screen.height_in_pixels.into(),
        )
    {
        return Err(Error::DesktopChanged);
    }
    let bgrx = setup
        .pixmap_formats
        .iter()
        .any(|f| f.depth == screen.root_depth && f.bits_per_pixel == 32)
        && setup.image_byte_order == ImageOrder::LSB_FIRST
        && screen
            .allowed_depths
            .iter()
            .flat_map(|depth| &depth.visuals)
            .any(|v| {
                v.visual_id == screen.root_visual
                    && (v.red_mask, v.green_mask, v.blue_mask) == (0xff0000, 0xff00, 0xff)
            });
    if !bgrx {
        return Err(Error::CaptureUnavailable);
    }
    let img = c
        .get_image(
            XImageFormat::Z_PIXMAP,
            screen.root,
            0,
            0,
            screen.width_in_pixels,
            screen.height_in_pixels,
            u32::MAX,
        )
        .map_err(unavailable)?
        .reply()
        .map_err(|_| Error::PermissionDenied)?;
    unpack_bgrx(b, img.data)
}

fn unpack_bgrx(b: Bounds, mut data: Vec<u8>) -> Result<RgbImage> {
    let pixels = (b.width * b.height) as usize;
    if data.len() != 4 * pixels {
        return Err(Error::CaptureUnavailable);
    }
    for i in 0..pixels {
        let rgb = [data[4 * i + 2], data[4 * i + 1], data[4 * i]];
        data[3 * i..3 * i + 3].copy_from_slice(&rgb);
    }
    data.truncate(3 * pixels);
    RgbImage::from_raw(b.width, b.height, data).ok_or(Error::InvalidDimensions)
}

// Preserve Pillow's helper order on Wayland. Select one installed helper before
// attempting capture, and never retry on refusal, timeout or invalid output.
fn wayland_image(path: &OsStr, runtime: &Path) -> Result<RgbImage> {
    if !runtime.is_absolute()
        || runtime
            .metadata()
            .map_err(unavailable)?
            .permissions()
            .mode()
            & 0o077
            != 0
    {
        return Err(Error::CaptureUnavailable);
    }
    let helpers: [(&str, &[&str]); 3] = [
        ("gnome-screenshot", &["-f"]),
        ("grim", &[]),
        ("spectacle", &["-n", "-b", "-f", "-o"]),
    ];
    let (program, args) = helpers
        .iter()
        .find_map(|(name, args)| {
            env::split_paths(path)
                .filter(|p| p.is_absolute())
                .map(|p| p.join(name))
                .find(|p| {
                    p.metadata()
                        .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
                })
                .map(|p| (p, *args))
        })
        .ok_or(Error::CaptureUnavailable)?;
    // These desktop helpers require an output filename. Use a private directory
    // on the session runtime filesystem and unlink before decoding via the FD.
    let dir = tempfile::Builder::new()
        .permissions(Permissions::from_mode(0o700))
        .tempdir_in(runtime)
        .map_err(unavailable)?;
    let output = dir.path().join("frame.png");
    let mut command = Command::new(program);
    command.args(args).arg(&output);
    run_helper(&mut command, Duration::from_secs(30))?;
    let file = File::open(output).map_err(unavailable)?;
    dir.close().map_err(unavailable)?;
    let metadata = file.metadata().map_err(unavailable)?;
    if !metadata.is_file() || metadata.len() > 512 * 1024 * 1024 {
        return Err(Error::InvalidDimensions);
    }
    let decoder = ImageReader::with_format(BufReader::new(file), ImageFormat::Png)
        .into_decoder()
        .map_err(unavailable)?;
    let (width, height) = decoder.dimensions();
    Bounds::pixels(width, height)?.raster()?;
    Ok(DynamicImage::from_decoder(decoder)
        .map_err(unavailable)?
        .into_rgb8())
}

fn run_helper(command: &mut Command, timeout: Duration) -> Result<()> {
    let mut child = command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(unavailable)?;
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(_)) => return Err(Error::PermissionDenied),
            Ok(None) if start.elapsed() < timeout => std::thread::sleep(Duration::from_millis(20)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Error::CaptureUnavailable);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_display_only() {
        assert_eq!(local_display(":1.2").unwrap(), "unix/:1.2");
        assert_eq!(local_display("unix:3").unwrap(), "unix/:3.0");
        for display in ["remote:0", "localhost:10", ":1:2", ":99999", ""] {
            assert!(local_display(display).is_err());
        }
    }

    #[test]
    fn x11_rejects_partial_data_and_preserves_channels() {
        let b = Bounds::pixels(2, 1).unwrap();
        assert!(unpack_bgrx(b, vec![0; 7]).is_err());
        let image = unpack_bgrx(b, vec![1, 2, 3, 0, 4, 5, 6, 255]).unwrap();
        assert_eq!(image.into_raw(), [3, 2, 1, 6, 5, 4]);
    }

    #[test]
    fn helper_denial_is_final_and_cleans_the_private_directory() {
        use std::os::unix::fs::symlink;
        let bin = tempfile::tempdir().unwrap();
        let runtime = tempfile::Builder::new()
            .permissions(Permissions::from_mode(0o700))
            .tempdir()
            .unwrap();
        symlink("/bin/false", bin.path().join("gnome-screenshot")).unwrap();
        symlink("/bin/true", bin.path().join("grim")).unwrap();
        assert!(matches!(
            wayland_image(bin.path().as_os_str(), runtime.path()),
            Err(Error::PermissionDenied)
        ));
        assert_eq!(runtime.path().read_dir().unwrap().count(), 0);
    }

    #[test]
    fn helper_timeout_stops_capture() {
        assert!(matches!(
            run_helper(Command::new("/bin/sleep").arg("2"), Duration::ZERO),
            Err(Error::CaptureUnavailable)
        ));
    }
}
