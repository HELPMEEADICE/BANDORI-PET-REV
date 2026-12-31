//! Read native Wayland output coordinates without requiring XWayland or a
//! second GUI event loop. No global cursor is exposed by these protocols.
use std::{
    collections::BTreeMap,
    os::fd::AsRawFd,
    time::{Duration, Instant},
};

use pet_window::MonitorInfo;
use wayland_client::{
    protocol::{wl_callback, wl_output, wl_registry},
    Connection, Dispatch, EventQueue, Proxy, QueueHandle, WEnum,
};
use wayland_protocols::xdg::xdg_output::zv1::client::{
    zxdg_output_manager_v1::ZxdgOutputManagerV1, zxdg_output_v1,
};

#[derive(Default)]
struct Output {
    object: Option<wl_output::WlOutput>,
    name: String,
    position: [i32; 2],
    logical_position: Option<[i32; 2]>,
    logical_size: Option<[i32; 2]>,
    mode: Option<[i32; 2]>,
    rotated: bool,
    scale: i32,
}

#[derive(Default)]
struct State {
    outputs: BTreeMap<u32, Output>,
    manager: Option<ZxdgOutputManagerV1>,
    done: bool,
}

impl Dispatch<wl_registry::WlRegistry, ()> for State {
    fn event(
        state: &mut Self,
        registry: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _: &(),
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        match event {
            wl_registry::Event::Global {
                name,
                interface,
                version,
            } => {
                if interface == wl_output::WlOutput::interface().name {
                    let output = registry.bind(name, version.min(4), qh, name);
                    state.outputs.insert(
                        name,
                        Output {
                            object: Some(output),
                            ..Output::default()
                        },
                    );
                } else if interface == ZxdgOutputManagerV1::interface().name {
                    state.manager = Some(registry.bind(name, version.min(3), qh, ()));
                }
            }
            wl_registry::Event::GlobalRemove { name } => {
                state.outputs.remove(&name);
            }
            _ => {}
        }
    }
}

impl Dispatch<wl_output::WlOutput, u32> for State {
    fn event(
        state: &mut Self,
        _: &wl_output::WlOutput,
        event: wl_output::Event,
        key: &u32,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        let Some(data) = state.outputs.get_mut(key) else {
            return;
        };
        match event {
            wl_output::Event::Geometry {
                x, y, transform, ..
            } => {
                data.position = [x, y];
                // Both reflected and ordinary quarter turns exchange axes.
                data.rotated = matches!(u32::from(transform), 1 | 3 | 5 | 7);
            }
            wl_output::Event::Mode {
                flags: WEnum::Value(flags),
                width,
                height,
                ..
            } if flags.contains(wl_output::Mode::Current) => data.mode = Some([width, height]),
            wl_output::Event::Scale { factor } => data.scale = factor,
            wl_output::Event::Name { name } => data.name = name,
            _ => {}
        }
    }
}

wayland_client::delegate_noop!(State: ignore ZxdgOutputManagerV1);

impl Dispatch<zxdg_output_v1::ZxdgOutputV1, u32> for State {
    fn event(
        state: &mut Self,
        _: &zxdg_output_v1::ZxdgOutputV1,
        event: zxdg_output_v1::Event,
        key: &u32,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        let Some(data) = state.outputs.get_mut(key) else {
            return;
        };
        match event {
            zxdg_output_v1::Event::LogicalPosition { x, y } => data.logical_position = Some([x, y]),
            zxdg_output_v1::Event::LogicalSize { width, height } => {
                data.logical_size = Some([width, height])
            }
            zxdg_output_v1::Event::Name { name } => data.name = name,
            _ => {}
        }
    }
}

impl Dispatch<wl_callback::WlCallback, ()> for State {
    fn event(
        state: &mut Self,
        _: &wl_callback::WlCallback,
        _: wl_callback::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        state.done = true;
    }
}

fn sync(
    connection: &Connection,
    queue: &mut EventQueue<State>,
    state: &mut State,
    deadline: Instant,
) -> Option<()> {
    state.done = false;
    connection.display().sync(&queue.handle(), ());
    loop {
        queue.flush().ok()?;
        queue.dispatch_pending(state).ok()?;
        if state.done {
            return Some(());
        }
        let remaining = deadline.checked_duration_since(Instant::now())?;
        let Some(reader) = queue.prepare_read() else {
            continue;
        };
        let mut fd = libc::pollfd {
            fd: reader.connection_fd().as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: the read guard owns a live connection and poll receives
        // exactly one writable descriptor. The deadline spans both round trips.
        let count = unsafe { libc::poll(&mut fd, 1, remaining.as_millis().max(1) as i32) };
        if count <= 0 || fd.revents & libc::POLLIN == 0 {
            return None;
        }
        reader.read().ok()?;
    }
}

pub(super) fn monitors() -> Option<Vec<(MonitorInfo, f64)>> {
    let deadline = Instant::now() + Duration::from_millis(60);
    let connection = Connection::connect_to_env().ok()?;
    let mut queue = connection.new_event_queue::<State>();
    let qh = queue.handle();
    let _registry = connection.display().get_registry(&qh, ());
    let mut state = State::default();
    sync(&connection, &mut queue, &mut state, deadline)?;
    if let Some(manager) = &state.manager {
        for (&key, output) in &state.outputs {
            manager.get_xdg_output(output.object.as_ref()?, &qh, key);
        }
    }
    sync(&connection, &mut queue, &mut state, deadline)?;
    Some(
        state
            .outputs
            .into_iter()
            .filter_map(|(key, output)| {
                let [x, y] = output.logical_position.unwrap_or(output.position);
                let (size, scale) = super::output_size(
                    output.mode,
                    output.logical_size,
                    output.rotated,
                    output.scale,
                )?;
                let geometry = [x, y, size[0], size[1]];
                let name = if output.name.is_empty() {
                    format!("wl-output-{key}")
                } else {
                    output.name
                };
                Some((
                    MonitorInfo {
                        name,
                        geometry,
                        // wl_output and xdg-output publish no reserved panel rectangles.
                        work: geometry,
                        is_primary: x == 0 && y == 0,
                        model: String::new(),
                        manufacturer: String::new(),
                        serial: String::new(),
                    },
                    scale,
                ))
            })
            .collect(),
    )
}
