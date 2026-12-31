//! The only guest import is a synchronous, capability-checked JSON call.
//! Validation and activation use the same linker. No start section may run.
use anyhow::{ensure, Context, Result};
use pet_plugin_rpc::worker::{Peer, MAX_MESSAGE};
use serde_json::{json, Value};
use std::{fs::File, io::Read, path::Path};
use wasmi::{
    Caller, Config, EnforcedLimits, Engine, Error, Extern, Linker, Memory, Module, Store,
    StoreLimits, StoreLimitsBuilder, TypedFunc,
};

#[cfg(test)]
mod tests;

const MAX_MODULE: u64 = 16 * 1024 * 1024;
const MAX_MEMORY: usize = 64 * 1024 * 1024;
const FUEL: u64 = 20_000_000;
const MAX_CALLS: usize = 64;

struct State {
    limits: StoreLimits,
    calls_left: usize,
    peer: Option<Peer>,
}

pub struct Guest {
    store: Store<State>,
    memory: Memory,
    alloc: TypedFunc<i32, i32>,
    handle: TypedFunc<(i32, i32), i64>,
    free: TypedFunc<(i32, i32), ()>,
}

impl Guest {
    pub fn load(root: &Path, entry: &Path) -> Result<Self> {
        let root = root.canonicalize()?;
        let path = root
            .join(entry)
            .canonicalize()
            .context("WASM entrypoint not found")?;
        ensure!(
            path.starts_with(&root)
                && path.is_file()
                && path
                    .extension()
                    .is_some_and(|s| s.eq_ignore_ascii_case("wasm")),
            "expected a .wasm file inside the plugin directory"
        );
        let mut bytes = Vec::new();
        File::open(path)?
            .take(MAX_MODULE + 1)
            .read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 <= MAX_MODULE,
            "WASM module exceeds 16 MiB"
        );
        Self::new(&bytes)
    }

    fn new(bytes: &[u8]) -> Result<Self> {
        let mut config = Config::default();
        config
            .allow_start_fn(false)
            .ignore_custom_sections(true)
            .consume_fuel(true)
            .enforced_limits(EnforcedLimits::strict());
        let engine = Engine::new(&config);
        let module = Module::new(&engine, bytes).context("invalid WASM module")?;
        let limits = StoreLimitsBuilder::new()
            .instances(1)
            .memories(1)
            .memory_size(MAX_MEMORY)
            .tables(1)
            .table_elements(65_536)
            .trap_on_grow_failure(true)
            .build();
        let mut store = Store::new(
            &engine,
            State {
                limits,
                calls_left: 0,
                peer: None,
            },
        );
        store.limiter(|state| &mut state.limits);
        let mut linker = Linker::new(&engine);
        linker.func_wrap("bandori", "call", host_call)?;
        let instance = linker
            .instantiate_and_start(&mut store, &module)
            .context("WASM instantiation failed (only bandori.call is available)")?;
        Ok(Self {
            memory: instance
                .get_memory(&store, "memory")
                .context("missing exported memory")?,
            alloc: instance
                .get_typed_func(&store, "bandori_alloc")
                .context("expected bandori_alloc(i32) -> i32")?,
            handle: instance
                .get_typed_func(&store, "bandori_handle")
                .context("expected bandori_handle(i32, i32) -> i64")?,
            free: instance
                .get_typed_func(&store, "bandori_free")
                .context("expected bandori_free(i32, i32)")?,
            store,
        })
    }

    pub fn attach(&mut self, peer: Peer) {
        self.store.data_mut().peer = Some(peer);
    }

    pub fn peer(&mut self) -> &mut Peer {
        self.store
            .data_mut()
            .peer
            .as_mut()
            .expect("authenticated before dispatch")
    }

    // Any trap or invalid buffer ends this worker. Never re-enter a guest after
    // a trap, even for cleanup: its allocator may already be inconsistent.
    pub fn invoke(&mut self, message: Value) -> Result<Value> {
        let input = serde_json::to_vec(&message)?;
        ensure!(input.len() <= MAX_MESSAGE, "WASM input exceeds 2 MiB");
        self.store.set_fuel(FUEL)?;
        self.store.data_mut().calls_left = MAX_CALLS;
        let len = input.len() as i32;
        let ptr = self.alloc.call(&mut self.store, len)?;
        self.memory.write(&mut self.store, ptr as usize, &input)?;
        let packed = self.handle.call(&mut self.store, (ptr, len))? as u64;
        let out = (packed >> 32) as usize;
        let size = packed as u32 as usize;
        ensure!(
            (1..=MAX_MESSAGE).contains(&size),
            "invalid WASM response length"
        );
        let end = out.checked_add(size).context("WASM response overflow")?;
        ensure!(
            end <= ptr as usize || out >= ptr as usize + input.len(),
            "overlapping WASM buffers"
        );
        let bytes = self
            .memory
            .data(&self.store)
            .get(out..end)
            .context("WASM response outside memory")?;
        let result = serde_json::from_slice(bytes).context("invalid WASM response JSON")?;
        self.free.call(&mut self.store, (out as i32, size as i32))?;
        self.free.call(&mut self.store, (ptr, len))?;
        Ok(result)
    }
}

fn host_call(
    mut caller: Caller<'_, State>,
    ptr: i32,
    len: i32,
    output: i32,
    capacity: i32,
) -> Result<i32, Error> {
    let memory = caller
        .get_export("memory")
        .and_then(Extern::into_memory)
        .ok_or_else(|| Error::new("missing guest memory"))?;
    if !(1..=MAX_MESSAGE).contains(&(len as usize))
        || !(1..=MAX_MESSAGE).contains(&(capacity as usize))
        || (output as usize).saturating_add(capacity as usize) > memory.data_size(&caller)
    {
        return Err(Error::new("invalid bandori.call buffer"));
    }
    let state = caller.data_mut();
    state.calls_left = state
        .calls_left
        .checked_sub(1)
        .ok_or_else(|| Error::new("WASM host call limit exceeded"))?;
    let mut bytes = vec![0; len as usize];
    memory.read(&caller, ptr as usize, &mut bytes)?;
    let mut request: Value =
        serde_json::from_slice(&bytes).map_err(|_| Error::new("invalid bandori.call JSON"))?;
    if !request.is_object() {
        return Err(Error::new("expected a bandori.call object"));
    }
    let params = request["params"].take();
    let method = request["method"]
        .as_str()
        .ok_or_else(|| Error::new("missing method"))?;
    if !params.is_object() {
        return Err(Error::new("expected an object for params"));
    }
    // Pass only an explicit SDK method and its parameters across the trust
    // boundary. Guest-supplied identities, frame kinds and IDs are never used.
    let response = if allowed(method) {
        let peer = caller
            .data_mut()
            .peer
            .as_mut()
            .ok_or_else(|| Error::new("no RPC connection"))?;
        peer.capability(method, params)
            .map_err(|e| Error::new(e.to_string()))?
    } else {
        json!({"error":{"code":"method_not_found","message":"Unsupported plugin API method"}})
    };
    let reply = serde_json::to_vec(&response).map_err(|e| Error::new(e.to_string()))?;
    if reply.len() > capacity as usize {
        return Err(Error::new("bandori.call response exceeds output capacity"));
    }
    memory.write(&mut caller, output as usize, &reply)?;
    Ok(reply.len() as i32)
}

fn allowed(method: &str) -> bool {
    matches!(
        method,
        "events.subscribe"
            | "events.unsubscribe"
            | "events.emit"
            | "services.call"
            | "services.call_next"
            | "services.register"
            | "services.unregister"
            | "commands.register"
            | "commands.unregister"
            | "tools.register"
            | "tools.unregister"
            | "ui.register"
            | "ui.update"
            | "ui.remove"
            | "storage.get"
            | "storage.set"
            | "storage.keys"
            | "storage.delete"
            | "network.request"
            | "filesystem.read_text"
            | "filesystem.write_text"
            | "filesystem.list"
            | "temporary.read"
            | "temporary.release"
            | "log.write"
    )
}
