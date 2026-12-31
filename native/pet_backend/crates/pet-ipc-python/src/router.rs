//! No Python references escape a call. Only the subscriber waits for work;
//! the Rust worker never acquires the GIL, including during destruction.
use super::runtime;
use pet_ipc::message;
use pet_ipc::router::{Event, Router, DEFAULT_SLOTS};
use pyo3::prelude::*;
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Mutex;

/// Batch Python-originated commands without constructing wire strings in
/// Python. A one-shot helper may only have one of the two lanes available.
#[pyclass(frozen, module = "bandori_core._pet_ipc")]
struct NativeSender {
    id: String,
    paths: [PathBuf; 2],
    lanes: Mutex<[Option<pet_ipc::Queue>; 2]>,
}

#[pymethods]
impl NativeSender {
    #[new]
    fn new(paths: [PathBuf; 2], id: String) -> Self {
        Self {
            id,
            paths,
            lanes: Mutex::new([None, None]),
        }
    }

    fn send(&self, py: Python<'_>, lines: Vec<String>) -> PyResult<bool> {
        py.detach(|| {
            let mut lanes = self.lanes.lock().map_err(runtime)?;
            let mut sent = false;
            for line in lines.into_iter().filter(|s| !s.is_empty()) {
                let reliable = message::is_reliable(&line);
                let index = reliable as usize;
                let lane = &mut lanes[index];
                if lane.is_none() {
                    *lane =
                        Some(pet_ipc::Queue::attach(&self.paths[index], true).map_err(runtime)?);
                }
                let frame = message::encode(&self.id, &line, "", "", reliable);
                if let Some(queue) = lane {
                    queue.publish(&frame).map_err(runtime)?;
                    sent = true;
                }
            }
            Ok(sent)
        })
    }

    fn close(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| {
            *self.lanes.lock().map_err(runtime)? = [None, None];
            Ok(())
        })
    }
}

#[pyclass(frozen, module = "bandori_core._pet_ipc")]
struct NativeRouter(Router);

#[pymethods]
impl NativeRouter {
    #[new]
    #[pyo3(signature = (paths, owner, topics, slots=None))]
    fn new(
        py: Python<'_>,
        paths: [PathBuf; 4],
        owner: String,
        topics: Vec<String>,
        slots: Option<[u32; 4]>,
    ) -> PyResult<Self> {
        py.detach(|| {
            Router::start(paths, owner, topics, slots.unwrap_or(DEFAULT_SLOTS))
                .map(Self)
                .map_err(runtime)
        })
    }

    #[pyo3(signature = (line, exclude_peer_id="", *, replay=false))]
    fn publish(
        &self,
        py: Python<'_>,
        line: &str,
        exclude_peer_id: &str,
        replay: bool,
    ) -> PyResult<bool> {
        py.detach(|| {
            self.0
                .publish(line, exclude_peer_id, replay)
                .map_err(runtime)
        })
    }

    fn subscribe(&self, py: Python<'_>, topics: Vec<String>) -> PyResult<()> {
        py.detach(|| self.0.subscribe(topics).map_err(runtime))
    }

    fn wait_ready(&self, py: Python<'_>) -> bool {
        py.detach(|| self.0.wait_ready())
    }

    fn sync(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.0.sync().map_err(runtime))
    }

    fn sync_settings(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.0.sync_settings().map_err(runtime))
    }

    fn settings_exited(&self, py: Python<'_>, peer: String) -> PyResult<()> {
        py.detach(|| self.0.settings_exited(peer).map_err(runtime))
    }

    fn drain(&self, py: Python<'_>) -> PyResult<Vec<Event>> {
        py.detach(|| self.0.drain().map_err(runtime))
    }

    fn position(&self, py: Python<'_>, instance: &str) -> PyResult<Option<String>> {
        py.detach(|| self.0.position(instance).map_err(runtime))
    }

    fn own_pet(
        &self,
        py: Python<'_>,
        instance: String,
        character: String,
        costume: String,
    ) -> PyResult<()> {
        py.detach(|| {
            self.0
                .own_pet(instance, character, costume)
                .map_err(runtime)
        })
    }

    #[pyo3(signature = (instance, *, replacing=false))]
    fn retire_pet(&self, py: Python<'_>, instance: &str, replacing: bool) -> PyResult<()> {
        py.detach(|| self.0.retire_pet(instance, replacing).map_err(runtime))
    }

    fn has_pet(&self, py: Python<'_>) -> PyResult<bool> {
        py.detach(|| self.0.has_pet().map_err(runtime))
    }

    fn chat_busy(&self, py: Python<'_>) -> PyResult<bool> {
        py.detach(|| self.0.chat_busy().map_err(runtime))
    }

    fn peers(&self, py: Python<'_>) -> PyResult<Vec<(String, String, String, bool)>> {
        py.detach(|| self.0.peers().map_err(runtime))
    }

    fn stats(&self, py: Python<'_>) -> PyResult<HashMap<&'static str, u64>> {
        let s = py.detach(|| self.0.stats().map_err(runtime))?;
        Ok(HashMap::from([
            ("received", s.received),
            ("forwarded", s.forwarded),
            ("coalesced", s.coalesced),
            ("dropped_transient", s.dropped_transient),
            ("dropped_reliable", s.dropped_reliable),
            ("rejected", s.rejected),
            ("rejected_retired", s.rejected_retired),
            ("rejected_malformed", s.rejected_malformed),
            ("rejected_route", s.rejected_route),
            ("events", s.events),
            ("event_overflow", s.event_overflow),
            ("read_errors", s.read_errors),
            ("publish_errors", s.publish_errors),
            ("shutdown_replies", s.shutdown_replies),
        ]))
    }

    fn close(&self, py: Python<'_>) {
        py.detach(|| self.0.close())
    }
}

#[pyfunction]
fn coalesce_latest_peer_positions(py: Python<'_>, raw_lines: Vec<String>) -> Vec<String> {
    py.detach(|| message::coalesce_latest_peer_positions(raw_lines))
}

#[pyfunction]
fn is_control_ipc_line(line: &str) -> bool {
    message::is_control(line.trim_end_matches(['\r', '\n']))
}

#[pyfunction]
fn is_reliable_ipc_line(line: &str) -> bool {
    message::is_reliable(line.trim_end_matches(['\r', '\n']))
}

#[pyfunction]
fn encode_envelope(
    sender: &str,
    line: &str,
    exclude: &str,
    message_id: &str,
    reliable: bool,
) -> String {
    message::encode(sender, line, exclude, message_id, reliable)
}

#[pyfunction]
fn decode_envelope(raw: &str) -> (String, String, String, String, bool) {
    let frame = message::decode_legacy(raw);
    (
        frame.sender,
        frame.line,
        frame.exclude,
        frame.message_id,
        frame.reliable,
    )
}

pub(super) fn install(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(coalesce_latest_peer_positions, module)?)?;
    module.add_class::<NativeSender>()?;
    module.add_class::<NativeRouter>()?;
    module.add_function(wrap_pyfunction!(is_control_ipc_line, module)?)?;
    module.add_function(wrap_pyfunction!(is_reliable_ipc_line, module)?)?;
    module.add_function(wrap_pyfunction!(encode_envelope, module)?)?;
    module.add_function(wrap_pyfunction!(decode_envelope, module)?)?;
    module.add("ROUTER_SLOTS", DEFAULT_SLOTS)?;
    Ok(())
}
