use crate::{animation::Frame, emoji::Emoji, geometry::Hit, paint};
use serde::Deserialize;
use slint::platform::{
    software_renderer::{
        MinimalSoftwareWindow as Window, PremultipliedRgbaColor as Pixel, RepaintBufferType,
    },
    Platform, WindowAdapter, WindowEvent,
};
use slint::{Image, Model, PhysicalSize, SharedPixelBuffer, VecModel};
use std::{cell::RefCell, collections::HashMap, rc::Rc};

slint::include_modules!();

#[derive(Clone, Debug, Deserialize, Hash, PartialEq, Eq)]
pub struct Item {
    pub action: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub glyph: String,
    pub color: [u8; 3],
    #[serde(default = "enabled")]
    pub enabled: bool,
}
fn enabled() -> bool {
    true
}

struct Software;
thread_local! {
    static CREATED:RefCell<Option<Rc<Window>>>=const {RefCell::new(None)};
}
impl Platform for Software {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, slint::PlatformError> {
        let win = Window::new(RepaintBufferType::NewBuffer);
        CREATED.with(|slot| slot.replace(Some(win.clone())));
        Ok(win)
    }
}
fn adapter() -> Rc<Window> {
    CREATED.with(|slot| slot.take().expect("Slint software adapter"))
}
fn draw(win: &Window, scale: f64, side: u32, buffer: &mut [u8]) {
    if win.scale_factor() != scale as f32 {
        win.dispatch_event(WindowEvent::ScaleFactorChanged {
            scale_factor: scale as f32,
        });
    }
    let size = PhysicalSize::new(side, side);
    if win.size() != size {
        win.set_size(size);
    }
    win.request_redraw();
    win.draw_if_needed(|r| {
        r.render(bytemuck::cast_slice_mut::<u8, Pixel>(buffer), side as usize);
    });
}
fn image(p: &tiny_skia::Pixmap) -> Image {
    Image::from_rgba8_premultiplied(SharedPixelBuffer::clone_from_slice(
        p.data(),
        p.width(),
        p.height(),
    ))
}

// At full opacity Qt paints directly at fractional coordinates. While
// fading, its offscreen opacity effect instead snaps whole tiles to pixels.
// Keep four subpixel phases per axis for the common quarter-step DPIs.
fn phase(origin: [i32; 2], scale: f64) -> [i8; 2] {
    origin.map(|x| {
        let pos = x as f64 * scale;
        ((pos - pos.round()) * 4.).round() as i8
    })
}

#[derive(Clone, Hash, Eq, PartialEq)]
struct TileKey(Item, bool, u32, [i8; 2]);

pub struct Renderer {
    emoji: Emoji,
    button: ButtonLayer,
    tile: Rc<Window>,
    menu: RadialMenu,
    scene: Rc<Window>,
    model: Rc<VecModel<OrbitItem>>,
    buttons: HashMap<TileKey, Image>,
    hubs: HashMap<(bool, bool, u32, i32), (Image, String)>,
}
impl Default for Renderer {
    fn default() -> Self {
        thread_local! {
            static INIT:()=slint::platform::set_platform(Box::new(Software)).expect("install Slint software renderer");
        }
        INIT.with(|_| {});
        let button = ButtonLayer::new().unwrap();
        let tile = adapter();
        button.set_family(
            if cfg!(windows) {
                "Microsoft YaHei UI"
            } else if cfg!(target_os = "macos") {
                "PingFang SC"
            } else {
                "Noto Sans CJK SC"
            }
            .into(),
        );
        let menu = RadialMenu::new().unwrap();
        let scene = adapter();
        let model = Rc::new(VecModel::default());
        menu.set_buttons(model.clone().into());
        Self {
            emoji: Emoji::default(),
            button,
            tile,
            menu,
            scene,
            model,
            buttons: HashMap::new(),
            hubs: HashMap::new(),
        }
    }
}

impl Renderer {
    fn button_image(
        &mut self,
        item: &Item,
        hover: bool,
        size: u32,
        scale: f64,
        offset: [i8; 2],
    ) -> Image {
        if self.buttons.len() >= 128 {
            self.buttons.clear();
        }
        self.buttons
            .entry(TileKey(item.clone(), hover, size, offset))
            .or_insert_with(|| {
                let mut p = paint::button(item, hover, size, offset);
                let glyph = item.glyph.trim();
                let badge = !glyph.is_empty()
                    && glyph.len() <= 5
                    && glyph
                        .chars()
                        .all(|c| c.is_ascii_alphanumeric() || ".+-".contains(c));
                let text = if badge {
                    glyph.to_ascii_uppercase()
                } else if self.emoji.draw(&mut p, glyph, 28., 38.) {
                    String::new()
                } else {
                    glyph.into()
                };
                self.button.set_art(image(&p));
                self.button.set_available(item.enabled);
                self.button.set_badge(badge);
                self.button.set_label(item.label.as_str().into());
                self.button.set_glyph(text.into());
                let mut buffer = SharedPixelBuffer::new(size, size);
                draw(&self.tile, scale, size, buffer.make_mut_bytes());
                Image::from_rgba8_premultiplied(buffer)
            })
            .clone()
    }
    pub fn paint(
        &mut self,
        items: &[Item],
        frame: &Frame,
        hover: Hit,
        locked: bool,
        scale: f64,
        output: &mut Vec<u8>,
    ) {
        let size = (80. * scale).round() as u32;
        let radius = (30. * frame.center_scale) as i32;
        if self.hubs.len() >= 128 {
            self.hubs.clear();
        }
        let (hub, text) = self
            .hubs
            .entry((locked, hover == Hit::Center, size, radius))
            .or_insert_with(|| {
                let mut p = paint::center(
                    radius as f32,
                    hover == Hit::Center,
                    size,
                    phase([150, 150], scale),
                );
                let glyph = if locked { "🔒" } else { "🔓" };
                let text = if self.emoji.draw(&mut p, glyph, 24., 46.) {
                    String::new()
                } else {
                    glyph.to_owned()
                };
                (image(&p), text)
            });
        self.menu.set_hub(hub.clone());
        self.menu.set_hub_text(text.as_str().into());
        self.menu
            .set_hub_opacity(frame.center_opacity.clamp(0., 1.) as f32);
        self.menu.set_reveal(frame.opacity as f32);
        while self.model.row_count() > items.len() {
            self.model.remove(self.model.row_count() - 1);
        }
        for (i, (item, &[left, top])) in items.iter().zip(&frame.positions).enumerate() {
            let shift = if frame.opacity == 1. {
                phase([left, top], scale)
            } else {
                [0; 2]
            };
            let art = self.button_image(item, hover == Hit::Item(i), size, scale, shift);
            let row = OrbitItem { left, top, art };
            if i == self.model.row_count() {
                self.model.push(row);
            } else {
                self.model.set_row_data(i, row);
            }
        }
        let side = (380. * scale).round() as u32;
        output.resize((side * side * 4) as usize, 0);
        draw(&self.scene, scale, side, output);
    }
}
