//! Override-redirect ARGB popup. Draw into a reusable server pixmap, then
//! publish the whole frame at once, even on servers with short request limits.
use std::rc::Rc;

use winit::dpi::{PhysicalPosition, PhysicalSize};
use winit::event_loop::ActiveEventLoop;
use winit::platform::x11::{WindowAttributesExtX11, WindowType};
use winit::raw_window_handle::{HasWindowHandle, RawWindowHandle};
use winit::window::{Window, WindowAttributes};
use x11rb::connection::{Connection, RequestConnection};
use x11rb::protocol::{
    randr::ConnectionExt as _,
    shape::{ConnectionExt as _, SK, SO},
    xproto::{
        ChangeWindowAttributesAux, ClipOrdering, ConfigureWindowAux, ConnectionExt as _,
        CreateGCAux, ImageFormat, KeyButMask, Rectangle, StackMode,
    },
};
use x11rb::rust_connection::RustConnection;

use super::{to_argb, Result};
use crate::geometry::{Placement, CENTER, HALF};
use crate::host::View;

pub(super) struct Display {
    conn: Rc<RustConnection>,
    root: u32,
    composited: bool,
}

impl Display {
    pub(super) fn new() -> Result<Self> {
        let (conn, screen) = x11rb::connect(None)?;
        let root = conn.setup().roots[screen].root;
        let atom = conn
            .intern_atom(false, format!("_NET_WM_CM_S{screen}").as_bytes())?
            .reply()?
            .atom;
        let composited = conn.get_selection_owner(atom)?.reply()?.owner != x11rb::NONE;
        Ok(Self {
            conn: Rc::new(conn),
            root,
            composited,
        })
    }

    pub(super) fn pointer(&self) -> Option<(bool, [f64; 2])> {
        let reply = self.conn.query_pointer(self.root).ok()?.reply().ok()?;
        let down = reply
            .mask
            .intersects(KeyButMask::BUTTON1 | KeyButMask::BUTTON2 | KeyButMask::BUTTON3);
        reply
            .same_screen
            .then_some((down, [reply.root_x.into(), reply.root_y.into()]))
    }

    pub(super) fn create(
        &self,
        events: &ActiveEventLoop,
        attrs: WindowAttributes,
        view: &View,
    ) -> Result<(Window, Overlay)> {
        let p = &view.placement;
        let origin = native_origin(&self.conn, self.root, p);
        let window = events.create_window(
            attrs
                .with_override_redirect(true)
                .with_x11_window_type(vec![WindowType::PopupMenu])
                .with_position(PhysicalPosition::new(origin[0], origin[1]))
                .with_inner_size(PhysicalSize::new(p.size, p.size)),
        )?;
        let RawWindowHandle::Xlib(handle) = window.window_handle()?.as_raw() else {
            return Err("missing Xlib handle".into());
        };
        let id = handle.window as u32;
        let depth = self.conn.get_geometry(id)?.reply()?.depth;
        if !self
            .conn
            .setup()
            .pixmap_formats
            .iter()
            .any(|format| format.depth == depth && format.bits_per_pixel == 32)
        {
            return Err(format!("X11 depth {depth} has no 32-bit pixel format").into());
        }
        let gc = self.conn.generate_id()?;
        self.conn
            .create_gc(gc, id, &CreateGCAux::new().graphics_exposures(0))?;
        let overlay = Overlay {
            conn: self.conn.clone(),
            root: self.root,
            id,
            gc,
            depth,
            pixmap: None,
            alpha: self.composited && depth == 32,
            origin,
            placement: None,
            pixels: Vec::new(),
            input: Vec::new(),
            bounds: Vec::new(),
        };
        Ok((window, overlay))
    }
}

fn native_origin(conn: &RustConnection, root: u32, placement: &Placement) -> [i32; 2] {
    let screen = &placement.screen;
    let native = conn
        .randr_get_monitors(root, true)
        .ok()
        .and_then(|cookie| cookie.reply().ok())
        .and_then(|reply| {
            reply.monitors.into_iter().find_map(|m| {
                let name = conn.get_atom_name(m.name).ok()?.reply().ok()?.name;
                name.eq_ignore_ascii_case(screen.name.as_bytes())
                    .then_some([i32::from(m.x), i32::from(m.y)])
            })
        })
        .unwrap_or([screen.geometry[0], screen.geometry[1]]);
    let offset = [
        placement.x - screen.geometry[0],
        placement.y - screen.geometry[1],
    ];
    std::array::from_fn(|axis| {
        native[axis] + (f64::from(offset[axis]) * screen.scale).round() as i32
    })
}

pub(super) struct Overlay {
    conn: Rc<RustConnection>,
    root: u32,
    id: u32,
    gc: u32,
    depth: u8,
    pixmap: Option<(u32, u16)>,
    alpha: bool,
    pub(super) origin: [i32; 2],
    placement: Option<Placement>,
    pixels: Vec<u8>,
    input: Vec<Rectangle>,
    bounds: Vec<Rectangle>,
}

impl Drop for Overlay {
    fn drop(&mut self) {
        let _ = self.conn.free_gc(self.gc);
        if let Some((pixmap, _)) = self.pixmap {
            let _ = self.conn.free_pixmap(pixmap);
        }
        let _ = self.conn.flush();
    }
}

impl Overlay {
    pub(super) fn show(&self, window: &Window) {
        window.set_visible(true);
        let _ = self.conn.configure_window(
            self.id,
            &ConfigureWindowAux::new().stack_mode(StackMode::ABOVE),
        );
        self.expose();
    }

    pub(super) fn expose(&self) {
        if let Some((pixmap, size)) = self.pixmap {
            let _ = self
                .conn
                .copy_area(pixmap, self.id, self.gc, 0, 0, 0, 0, size, size);
            let _ = self.conn.flush();
        }
    }

    pub(super) fn present(&mut self, window: &Window, view: &View) -> Result<()> {
        let p = &view.placement;
        let size = p.size as u16;
        if self.placement.as_ref() != Some(p) {
            self.origin = native_origin(&self.conn, self.root, p);
            window.set_outer_position(PhysicalPosition::new(self.origin[0], self.origin[1]));
            let _ = window.request_inner_size(PhysicalSize::new(p.size, p.size));
            self.placement = Some(p.clone());
        }
        let pixmap = match self.pixmap {
            Some((pixmap, side)) if side == size => pixmap,
            _ => {
                let pixmap = self.conn.generate_id()?;
                self.conn
                    .create_pixmap(self.depth, pixmap, self.id, size, size)?;
                self.conn.change_window_attributes(
                    self.id,
                    &ChangeWindowAttributesAux::new().background_pixmap(pixmap),
                )?;
                if let Some((old, _)) = self.pixmap.replace((pixmap, size)) {
                    self.conn.free_pixmap(old)?;
                }
                pixmap
            }
        };

        self.pixels.resize(view.pixels.len(), 0);
        to_argb(&view.pixels, &mut self.pixels);
        let stride = usize::from(size) * 4;
        let rows = (self.conn.maximum_request_bytes().saturating_sub(32) / stride).max(1);
        for (i, part) in self.pixels.chunks(rows * stride).enumerate() {
            self.conn.put_image(
                ImageFormat::Z_PIXMAP,
                pixmap,
                self.gc,
                size,
                (part.len() / stride) as u16,
                0,
                (i * rows) as i16,
                0,
                self.depth,
                part,
            )?;
        }

        input_shape(&mut self.input, view.positions(), p.screen.scale);
        self.conn.shape_rectangles(
            SO::SET,
            SK::INPUT,
            ClipOrdering::UNSORTED,
            self.id,
            0,
            0,
            &self.input,
        )?;
        if !self.alpha {
            // An X server without a compositor (e.g. Xvfb) ignores alpha.
            // Restrict actual window bounds to colored runs instead.
            opaque_shape(&mut self.bounds, &view.pixels, stride);
            self.conn.shape_rectangles(
                SO::SET,
                SK::BOUNDING,
                ClipOrdering::UNSORTED,
                self.id,
                0,
                0,
                &self.bounds,
            )?;
        }
        self.expose();
        Ok(())
    }
}

fn input_shape(region: &mut Vec<Rectangle>, positions: &[[i32; 2]], scale: f64) {
    region.clear();
    let physical = |v: i32| (f64::from(v) * scale).ceil() as i16;
    let mut push = |x, y, w, h| {
        let (left, top) = (physical(x), physical(y));
        region.push(Rectangle {
            x: left,
            y: top,
            width: (physical(x + w) - left) as u16,
            height: (physical(y + h) - top) as u16,
        });
    };
    for &[x, y] in positions {
        push(x, y, 2 * HALF, 2 * HALF)
    }
    // Keep the strict distance < 40 hit rule, even at fractional scales.
    for dy in 1 - HALF..HALF {
        let dx = ((HALF * HALF - 1 - dy * dy) as u32).isqrt() as i32;
        push(CENTER - dx, CENTER + dy, 2 * dx + 1, 1);
    }
}

fn opaque_shape(region: &mut Vec<Rectangle>, pixels: &[u8], stride: usize) {
    region.clear();
    for (y, row) in pixels.chunks_exact(stride).enumerate() {
        let mut start = None;
        for (x, alpha) in row
            .as_chunks::<4>()
            .0
            .iter()
            .map(|p| p[3])
            .chain([0])
            .enumerate()
        {
            if alpha >= 64 {
                start.get_or_insert(x);
            } else if let Some(left) = start.take() {
                region.push(Rectangle {
                    x: left as i16,
                    y: y as i16,
                    width: (x - left) as u16,
                    height: 1,
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn menu_hit_regions_include_rectangular_items_but_exclude_padding() {
        for scale in [1.0, 1.25, 2.0] {
            let mut shape = vec![];
            input_shape(&mut shape, &[[150, 40]], scale);
            let contains = |x: i32, y: i32| {
                let [x, y] = [x, y].map(|v| (f64::from(v) * scale).ceil() as i16);
                shape.iter().any(|r| {
                    (r.x..r.x + r.width as i16).contains(&x)
                        && (r.y..r.y + r.height as i16).contains(&y)
                })
            };
            assert!(contains(150, 40) && contains(229, 119) && contains(190, 229));
            assert!(!contains(230, 119) && !contains(190, 230) && !contains(150, 150));
        }
    }
}
