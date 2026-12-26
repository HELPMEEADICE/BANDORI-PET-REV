//! Wayland compositors own the global origin. The companion places one
//! transparent work-area-sized toplevel per menu. Only the menu-sized part of
//! each sparse ARGB shm buffer is written to or damaged during animation.
use std::cell::RefCell;
use std::rc::Rc;

use smithay_client_toolkit::shm::{
    slot::{Buffer, SlotPool},
    Shm,
};
use wayland_client::{
    backend::{Backend, ObjectId},
    globals::{registry_queue_init, GlobalListContents},
    protocol::{wl_registry, wl_shm, wl_surface::WlSurface},
    Connection, Dispatch, EventQueue, Proxy, QueueHandle,
};
use winit::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use winit::event_loop::{ActiveEventLoop, OwnedDisplayHandle};
use winit::platform::wayland::WindowAttributesExtWayland;
use winit::raw_window_handle::{
    HasDisplayHandle, HasWindowHandle, RawDisplayHandle, RawWindowHandle,
};
use winit::window::{Window, WindowAttributes};

use super::{
    companion::{Companion, Registration},
    to_argb, Result,
};
use crate::geometry::{Placement, Screen, SIDE};
use crate::host::View;

const APP_ID: &str = "io.github.bandoripet.BandoriPet";

struct State;

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for State {
    fn event(
        _: &mut Self,
        _: &wl_registry::WlRegistry,
        _: wl_registry::Event,
        _: &GlobalListContents,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

wayland_client::delegate_noop!(State: ignore wl_shm::WlShm);

pub(super) struct Display {
    conn: Connection,
    queue: Rc<RefCell<EventQueue<State>>>,
    shm: Shm,
    companion: Companion,
    // Release winit's display only after all guest objects are gone.
    _owner: OwnedDisplayHandle,
}

impl Display {
    pub(super) fn new(events: &ActiveEventLoop) -> Result<Self> {
        let owner = events.owned_display_handle();
        let RawDisplayHandle::Wayland(display) = owner.display_handle()?.as_raw() else {
            return Err("missing Wayland connection".into());
        };
        // SAFETY: owner keeps this connection alive and outlives all overlays.
        // Our guest queue only dispatches our own buffer releases.
        let backend = unsafe { Backend::from_foreign_display(display.display.as_ptr().cast()) };
        let conn = Connection::from_backend(backend);
        let (globals, queue) = registry_queue_init::<State>(&conn)?;
        let shm: wl_shm::WlShm = globals.bind(&queue.handle(), 1..=1, ())?;
        Ok(Self {
            conn,
            queue: Rc::new(RefCell::new(queue)),
            shm: shm.into(),
            companion: Companion::connect()?,
            _owner: owner,
        })
    }

    pub(super) fn create(
        &self,
        events: &ActiveEventLoop,
        attrs: WindowAttributes,
        view: &View,
    ) -> Result<(Window, Overlay)> {
        let screen = &view.placement.screen;
        let [_, _, w, h] = screen.available;
        let registration = self.companion.register(screen)?;
        let window = events.create_window(
            attrs
                .with_name(APP_ID, "bandori-radial")
                .with_title(registration.title())
                .with_inner_size(LogicalSize::new(w.max(1), h.max(1))),
        )?;
        let RawWindowHandle::Wayland(handle) = window.window_handle()?.as_raw() else {
            return Err("missing wl_surface".into());
        };
        // SAFETY: Popup drops Overlay before the owning winit window. This
        // wl_surface is borrowed and must not be destroyed by the guest.
        let id =
            unsafe { ObjectId::from_ptr(WlSurface::interface(), handle.surface.as_ptr().cast()) }?;
        let surface = WlSurface::from_id(&self.conn, id)?;
        let overlay = Overlay {
            _registration: registration,
            screen: screen.clone(),
            surface,
            queue: self.queue.clone(),
            shm: Shm::from(self.shm.wl_shm().clone()),
            pool: SlotPool::new(4096, &self.shm)?,
            frames: Vec::new(),
            last: None,
        };
        Ok((window, overlay))
    }
}

pub(super) struct Overlay {
    pub(super) screen: Screen,
    _registration: Registration,
    surface: WlSurface,
    queue: Rc<RefCell<EventQueue<State>>>,
    shm: Shm,
    pool: SlotPool,
    frames: Vec<Frame>,
    last: Option<Tile>,
}

struct Frame {
    buffer: Buffer,
    previous: Option<Tile>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Tile {
    origin: [i32; 2],
    size: i32,
}

impl Tile {
    fn new(p: &Placement, scale: f64) -> Self {
        let [left, top, ..] = p.screen.available;
        let origin = [p.x - left, p.y - top].map(|v| (f64::from(v) * scale).round() as i32);
        Self {
            origin,
            size: (f64::from(SIDE) * scale).round() as i32,
        }
    }

    fn rows(
        self,
        size: PhysicalSize<u32>,
        canvas: &mut [u8],
        mut f: impl FnMut(&mut [u8], usize, usize),
    ) {
        let [x, y] = self.origin;
        let left = x.max(0);
        let right = (x + self.size).min(size.width as i32);
        if right <= left {
            return;
        }
        let stride = size.width as usize * 4;
        for row in y.max(0)..(y + self.size).min(size.height as i32) {
            let offset = row as usize * stride;
            let dest = &mut canvas[offset + left as usize * 4..offset + right as usize * 4];
            f(dest, (left - x) as usize, (row - y) as usize);
        }
    }

    fn paint(self, size: PhysicalSize<u32>, canvas: &mut [u8], src: &[u8], side: usize) {
        let dest_side = self.size as usize;
        self.rows(size, canvas, |dest, x, y| {
            let row = y * side / dest_side * side * 4;
            if dest_side == side {
                let start = row + x * 4;
                to_argb(&src[start..start + dest.len()], dest);
            } else {
                // Before the initial fractional scale event, the compositor
                // can still be using its previous integer buffer scale.
                for (column, pixel) in dest.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                    let at = row + (x + column) * side / dest_side * 4;
                    to_argb(&src[at..at + 4], pixel);
                }
            }
        });
    }

    fn damage(self, surface: &WlSurface) {
        if surface.version() >= 4 {
            surface.damage_buffer(self.origin[0], self.origin[1], self.size, self.size);
        } else {
            surface.damage(0, 0, i32::MAX, i32::MAX);
        }
    }
}

impl Overlay {
    pub(super) fn local(
        &self,
        window: &Window,
        view: &View,
        point: PhysicalPosition<f64>,
    ) -> [f64; 2] {
        let tile = Tile::new(&view.placement, window.scale_factor());
        let scale = f64::from(SIDE) / f64::from(tile.size);
        [
            (point.x - f64::from(tile.origin[0])) * scale,
            (point.y - f64::from(tile.origin[1])) * scale,
        ]
    }

    pub(super) fn present(&mut self, window: &Window, view: &View) -> Result<bool> {
        self.queue.borrow_mut().dispatch_pending(&mut State)?;
        let size = window.inner_size();
        let (width, height) = (size.width as i32, size.height as i32);
        if width <= 0 || height <= 0 {
            return Ok(false);
        }
        let stride = width
            .checked_mul(4)
            .ok_or("Wayland overlay width overflow")?;
        stride
            .checked_mul(height)
            .ok_or("Wayland overlay exceeds shm buffer limits")?;
        if self
            .frames
            .first()
            .is_some_and(|frame| frame.buffer.height() != height || frame.buffer.stride() != stride)
        {
            self.frames.clear();
            // A fresh, sparse mapping also guarantees zeroed padding after a resize.
            self.pool = SlotPool::new(4096, &self.shm)?;
            self.last = None;
        }

        let frame = if let Some(index) = self
            .frames
            .iter()
            .position(|f| f.buffer.canvas(&mut self.pool).is_some())
        {
            &mut self.frames[index]
        } else {
            if self.frames.len() >= 2 {
                return Ok(false);
            }
            let (buffer, _) =
                self.pool
                    .create_buffer(width, height, stride, wl_shm::Format::Argb8888)?;
            self.frames.push(Frame {
                buffer,
                previous: None,
            });
            self.frames.last_mut().unwrap()
        };

        let canvas = frame
            .buffer
            .canvas(&mut self.pool)
            .ok_or("busy Wayland buffer")?;
        let tile = Tile::new(&view.placement, window.scale_factor());
        if let Some(old) = frame.previous.filter(|old| *old != tile) {
            old.rows(size, canvas, |row, _, _| row.fill(0));
        }
        tile.paint(size, canvas, &view.pixels, view.placement.size as usize);
        frame.previous = Some(tile);
        if let Some(old) = self.last.filter(|old| *old != tile) {
            old.damage(&self.surface);
        }
        self.last = Some(tile);
        frame.buffer.attach_to(&self.surface)?;
        tile.damage(&self.surface);
        self.surface.commit();
        self.queue.borrow().flush()?;
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fractional_output_coordinates_and_offscreen_padding() {
        let p = Placement {
            x: -1310,
            y: 12,
            size: 475,
            screen: Screen {
                name: "DP".into(),
                geometry: [-1280, 0, 1280, 800],
                available: [-1280, 32, 1280, 768],
                scale: 1.25,
            },
        };
        let tile = Tile::new(&p, 1.25);
        assert_eq!(tile.origin, [-38, -25]);
        let mut canvas = [0; 3 * 4 * 4];
        let mut src = vec![0; 475 * 475 * 4];
        let at = (25 * 475 + 38) * 4;
        src[at..at + 4].copy_from_slice(&[30, 40, 50, 60]);
        tile.paint(PhysicalSize::new(3, 4), &mut canvas, &src, 475);
        assert_eq!(canvas[..4], 0x3c1e2832_u32.to_ne_bytes());
        assert!(canvas[4..].iter().all(|&byte| byte == 0));
    }
}
