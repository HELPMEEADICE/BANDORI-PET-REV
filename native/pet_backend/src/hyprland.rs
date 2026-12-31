//! Optional head tracking for compositors without the desktop companion.
//! Query only cursorpos. A pointer event inside our own surface anchors the
//! result without reading a list of applications, windows or their titles.
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const PERIOD: Duration = Duration::from_nanos(16_666_667);
const EXPIRY: Duration = Duration::from_millis(250);
const REQUEST: &[u8] = b"j/cursorpos";

fn socket_path(runtime: &Path, signature: &str, exists: impl Fn(&Path) -> bool) -> Option<PathBuf> {
    if !runtime.is_absolute()
        || signature.is_empty()
        || matches!(signature, "." | "..")
        || !signature
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
    {
        return None;
    }
    let modern = runtime.join("hypr").join(signature).join(".socket.sock");
    let legacy = Path::new("/tmp/hypr").join(signature).join(".socket.sock");
    Some(if !exists(&modern) && exists(&legacy) {
        legacy
    } else {
        modern
    })
}

fn parse(raw: &[u8]) -> Option<[f64; 2]> {
    let text = std::str::from_utf8(raw).ok()?.trim();
    let pair = if text.starts_with('{') {
        let v: serde_json::Value = serde_json::from_str(text).ok()?;
        [v["x"].as_f64()?, v["y"].as_f64()?]
    } else {
        let (x, y) = text.split_once(',')?;
        [x.trim().parse().ok()?, y.trim().parse().ok()?]
    };
    pair.iter()
        .all(|x| x.abs() <= i32::MAX as f64)
        .then_some(pair)
}

struct Probe<S> {
    stream: S,
    sent: usize,
    reply: [u8; 256],
    used: usize,
    started: Instant,
}

impl<S: Read + Write> Probe<S> {
    fn new(stream: S, now: Instant) -> Self {
        Self {
            stream,
            sent: 0,
            reply: [0; 256],
            used: 0,
            started: now,
        }
    }

    // All I/O is nonblocking. Resume a partial write/read on a later frame.
    fn exchange(&mut self, now: Instant) -> io::Result<Option<[f64; 2]>> {
        if now.duration_since(self.started) >= EXPIRY {
            return Err(io::ErrorKind::TimedOut.into());
        }
        if self.sent < REQUEST.len() {
            match self.stream.write(&REQUEST[self.sent..]) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(n) => self.sent += n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(None),
                Err(e) => return Err(e),
            }
            if self.sent < REQUEST.len() {
                return Ok(None);
            }
        }
        loop {
            if self.used == self.reply.len() {
                return Err(io::ErrorKind::InvalidData.into());
            }
            match self.stream.read(&mut self.reply[self.used..]) {
                Ok(0) => {
                    return parse(&self.reply[..self.used])
                        .map(Some)
                        .ok_or_else(|| io::ErrorKind::InvalidData.into())
                }
                Ok(n) => self.used += n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(None),
                Err(e) => return Err(e),
            }
        }
    }
}

#[derive(Default)]
struct Tracking<S> {
    active: Option<Probe<S>>,
    next: Option<Instant>,
    origin: Option<[f64; 2]>,
    target: Option<((f32, f32), Instant)>,
}

impl<S: Read + Write> Tracking<S> {
    fn update(
        &mut self,
        now: Instant,
        allowed: bool,
        local: Option<(f32, f32)>,
        scale: f64,
        open: impl FnOnce() -> io::Result<S>,
    ) {
        if !allowed {
            self.active = None;
            self.origin = None;
            self.target = None;
            return;
        }
        if self.active.is_none()
            && (self.origin.is_some() || local.is_some())
            && self.next.is_none_or(|at| now >= at)
        {
            self.next = Some(now + PERIOD);
            match open() {
                Ok(stream) => self.active = Some(Probe::new(stream, now)),
                Err(_) => self.next = Some(now + EXPIRY),
            }
        }
        let Some(probe) = self.active.as_mut() else {
            return;
        };
        match probe.exchange(now) {
            Ok(None) => return,
            Ok(Some([x, y])) => {
                if let Some((cx, cy)) = local {
                    self.origin = Some([x - f64::from(cx) / scale, y - f64::from(cy) / scale]);
                }
                if let Some([left, top]) = self.origin {
                    self.target = Some((((x - left) as f32, (y - top) as f32), now));
                }
            }
            Err(_) => self.next = Some(now + EXPIRY),
        }
        self.active = None;
    }

    fn cursor(&self, now: Instant, scale: f64) -> Option<(f32, f32)> {
        let ((x, y), at) = self.target?;
        (now.duration_since(at) < EXPIRY).then_some((x * scale as f32, y * scale as f32))
    }
}

#[cfg(target_os = "linux")]
pub struct Pointer {
    endpoint: Option<PathBuf>,
    tracker: Tracking<socket2::Socket>,
}

#[cfg(target_os = "linux")]
impl Pointer {
    pub fn new() -> Self {
        let endpoint = std::env::var_os("XDG_RUNTIME_DIR").and_then(|dir| {
            let signature = std::env::var("HYPRLAND_INSTANCE_SIGNATURE").ok()?;
            socket_path(Path::new(&dir), &signature, Path::exists)
        });
        Self {
            endpoint,
            tracker: Tracking {
                active: None,
                next: None,
                origin: None,
                target: None,
            },
        }
    }

    pub fn poll(&mut self, allowed: bool, local: Option<(f32, f32)>, scale: f64) {
        let Some(path) = self.endpoint.as_ref() else {
            return;
        };
        self.tracker
            .update(Instant::now(), allowed, local, scale, || {
                use socket2::{Domain, SockAddr, Socket, Type};
                let client = Socket::new(Domain::UNIX, Type::STREAM, None)?;
                client.set_nonblocking(true)?;
                client.connect(&SockAddr::unix(path)?)?;
                Ok(client)
            });
    }

    pub fn cursor(&self, scale: f64) -> Option<(f32, f32)> {
        self.tracker.cursor(Instant::now(), scale)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[derive(Default)]
    struct Peer {
        sent: Vec<u8>,
        reply: Cursor<Vec<u8>>,
        stall: bool,
    }
    impl Peer {
        fn sample(reply: &str) -> Self {
            Self {
                reply: Cursor::new(reply.as_bytes().to_vec()),
                ..Self::default()
            }
        }
    }
    impl Read for Peer {
        fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
            assert_eq!(self.sent, REQUEST);
            if self.stall {
                return Err(io::ErrorKind::WouldBlock.into());
            }
            self.reply.read(bytes)
        }
    }
    impl Write for Peer {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.sent.write(bytes)
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn prefer_runtime_endpoint_and_reject_path_components() {
        let dir = std::env::temp_dir();
        let primary = dir.join("hypr/a_b-2/.socket.sock");
        assert_eq!(socket_path(&dir, "a_b-2", |_| true), Some(primary.clone()));
        assert_eq!(
            socket_path(&dir, "a_b-2", |p| p != primary),
            Some(PathBuf::from("/tmp/hypr/a_b-2/.socket.sock"))
        );
        for input in ["", "..", ".", "a/b", r"a\b", "x y"] {
            assert!(socket_path(&dir, input, |_| true).is_none());
        }
    }

    #[test]
    fn anchor_on_our_surface_limit_rate_and_expire_samples() {
        let now = Instant::now();
        let mut state = Tracking::default();
        state.update(now, false, Some((3., 8.)), 2., || panic!("denied"));
        state.update(now, true, None, 2., || panic!("no anchor yet"));
        state.update(now, true, Some((30., 45.)), 1.5, || {
            Ok(Peer::sample(r#"{"x":-80.0,"y":230}"#))
        });
        assert_eq!(state.cursor(now, 1.5), Some((30., 45.)));
        state.update(
            now + PERIOD - Duration::from_nanos(1),
            true,
            None,
            1.5,
            || panic!("exceeded 60Hz"),
        );
        state.update(now + PERIOD, true, None, 1.5, || {
            Ok(Peer::sample("10, -20"))
        });
        assert_eq!(state.cursor(now + PERIOD, 1.5), Some((165., -330.)));
        assert!(state.cursor(now + PERIOD + EXPIRY, 1.5).is_none());
        state.update(now + PERIOD * 2, true, None, 1., || {
            Ok(Peer {
                stall: true,
                ..Peer::default()
            })
        });
        assert!(state.active.is_some());
        state.update(now + PERIOD * 2, false, None, 1., || panic!("revoked"));
        assert!(state.active.is_none() && state.cursor(now + PERIOD * 2, 1.).is_none());
        state.update(now + PERIOD * 3, true, None, 1., || {
            panic!("must reacquire anchor")
        });
    }

    #[test]
    fn stalled_or_invalid_compositor_replies_cannot_extend_tracking() {
        let now = Instant::now();
        for malformed in [
            b"".as_slice(),
            b"1,NaN",
            b"-inf,2",
            b"{}",
            b"{\"x\":1,\"y\":\"2\"}",
            b"2,4,8",
            &[b'0'; 256],
        ] {
            let peer = Peer::sample(std::str::from_utf8(malformed).unwrap());
            let mut probe = Probe::new(peer, now);
            assert_eq!(
                probe.exchange(now).unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
        let mut probe = Probe::new(
            Peer {
                stall: true,
                ..Peer::default()
            },
            now,
        );
        assert_eq!(probe.exchange(now).unwrap(), None);
        assert_eq!(
            probe.exchange(now + EXPIRY).unwrap_err().kind(),
            io::ErrorKind::TimedOut
        );
    }
}
