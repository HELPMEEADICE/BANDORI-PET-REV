use anyhow::{ensure, Context, Result};
use mlua::{
    ChunkMode, Function, HookTriggers, Lua, LuaSerdeExt, SerializeOptions, StdLib, Table,
    Value as LuaValue, VmState,
};
use pet_plugin_rpc::MAX_MESSAGE_BYTES;
use serde_json::{json, Value};
use std::{cell::Cell, fs, path::Path, rc::Rc};

const MEMORY: usize = 64 << 20;
const TICKS: u32 = 2_000;

pub struct Guest {
    lua: Lua,
    budget: Rc<Cell<u32>>,
    invoke: Function,
    deactivate: Option<Function>,
}

fn source(lua: &Lua, root: &Path, entry: &Path) -> Result<Function> {
    let path = root.join(entry).canonicalize()?;
    ensure!(
        path.starts_with(root) && path.is_file(),
        "Lua source is outside its package"
    );
    ensure!(
        path.metadata()?.len() <= 16 << 20,
        "Lua source exceeds 16 MiB"
    );
    let text = fs::read_to_string(path)?;
    Ok(lua
        .load(text.trim_start_matches('\u{feff}'))
        .set_mode(ChunkMode::Text)
        .set_name(format!("@{}", entry.display()))
        .into_function()?)
}

fn environment(limit: usize) -> Result<Lua> {
    let libraries = StdLib::MATH | StdLib::STRING | StdLib::TABLE;
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    let libraries = libraries | StdLib::BIT | StdLib::JIT;
    let lua = Lua::new_with(libraries, Default::default())?;
    lua.set_memory_limit(limit)?;
    // Disable generated traces before exposing a script: LuaJIT count hooks
    // fire only in the interpreter. No guest may re-enable the compiler.
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    lua.load("jit.off(); jit.flush()").exec()?;
    let globals = lua.globals();
    for key in [
        "jit",
        "load",
        "loadstring",
        "dofile",
        "loadfile",
        "getfenv",
        "setfenv",
        "newproxy",
        "collectgarbage",
        "module",
        "coroutine",
        "require",
        "package",
        "io",
        "os",
        "debug",
        "ffi",
    ] {
        globals.raw_set(key, LuaValue::Nil)?;
    }
    Ok(lua)
}

// A small Lua table can describe exponentially many JSON values by sharing
// children. Bound expansion while walking the table, before serializing it.
fn to_json(value: LuaValue, depth: u16, remaining: &mut usize) -> Result<Value> {
    ensure!(depth <= 96, "Plugin value exceeds JSON nesting limit");
    let mut cost = |size| -> Result<()> {
        *remaining = remaining
            .checked_sub(size)
            .context("Plugin value exceeds RPC capacity")?;
        Ok(())
    };
    cost(1)?;
    Ok(match value {
        LuaValue::Nil => Value::Null,
        LuaValue::Boolean(b) => json!(b),
        LuaValue::Integer(i) => json!(i),
        LuaValue::Number(n) if n.is_finite() => json!(n),
        LuaValue::String(s) => {
            cost(s.as_bytes().len())?;
            json!(s.to_str()?.as_ref())
        }
        LuaValue::Table(t) => {
            let mut object = serde_json::Map::new();
            let mut array = true;
            for pair in t.pairs::<LuaValue, LuaValue>() {
                let (key, child) = pair?;
                let key = match key {
                    LuaValue::Integer(index) if index > 0 => index.to_string(),
                    LuaValue::String(key) => {
                        array = false;
                        key.to_str()?.to_string()
                    }
                    _ => anyhow::bail!("Plugin table keys must be text or array indices"),
                };
                *remaining = remaining
                    .checked_sub(key.len() + 2)
                    .context("Plugin table exceeds RPC capacity")?;
                let item = to_json(child, depth + 1, remaining)?;
                object.insert(key, item);
            }
            if array
                && !object.is_empty()
                && (1..=object.len()).all(|n| object.contains_key(&n.to_string()))
            {
                Value::Array(
                    (1..=object.len())
                        .map(|n| object.swap_remove(&n.to_string()).unwrap_or_default())
                        .collect(),
                )
            } else {
                Value::Object(object)
            }
        }
        _ => anyhow::bail!("Plugin value is not JSON-compatible"),
    })
}

fn from_json(lua: &Lua, value: &Value) -> mlua::Result<LuaValue> {
    lua.to_value_with(
        value,
        SerializeOptions::new()
            .serialize_none_to_null(false)
            .serialize_unit_to_null(false),
    )
}

impl Guest {
    pub fn validate(root: &Path, entry: &Path) -> Result<()> {
        source(&environment(8 << 20)?, &root.canonicalize()?, entry)?;
        Ok(())
    }

    pub fn activate(
        root: &Path,
        entry: &Path,
        id: &str,
        transport: impl Fn(&str, Value) -> Result<Value> + 'static,
    ) -> Result<Self> {
        let root = root.canonicalize()?;
        let lua = environment(MEMORY)?;
        let cache = lua.create_table()?;
        let package = root.clone();
        lua.globals().set(
            "require",
            lua.create_function(move |lua, name: String| {
                if name.len() > 256
                    || !name.split('.').all(|p| {
                        !p.is_empty() && p.chars().all(|c| c.is_alphanumeric() || c == '_')
                    })
                {
                    return Err(mlua::Error::runtime("Invalid module name"));
                }
                let existing: LuaValue = cache.raw_get(name.as_str())?;
                if !existing.is_nil() {
                    return Ok(existing);
                }
                let relative = name.replace('.', "/");
                let mut path = Path::new(&relative).with_extension("lua");
                if !package.join(&path).is_file() {
                    path = Path::new(&relative).join("init.lua");
                }
                let module = source(lua, &package, &path).map_err(mlua::Error::external)?;
                cache.raw_set(name.as_str(), true)?;
                let value: LuaValue = match module.call::<LuaValue>(()) {
                    Ok(LuaValue::Nil) => LuaValue::Boolean(true),
                    Ok(other) => other,
                    Err(e) => {
                        cache.raw_set(name, LuaValue::Nil)?;
                        return Err(e);
                    }
                };
                cache.raw_set(name, value.clone())?;
                Ok(value)
            })?,
        )?;

        let rpc = lua.create_function(move |lua, (method, params): (String, LuaValue)| {
            let mut capacity = MAX_MESSAGE_BYTES;
            let data = to_json(params, 0, &mut capacity).map_err(mlua::Error::external)?;
            match transport(&method, data) {
                Ok(value) => Ok((true, from_json(lua, &value)?)),
                Err(error) => Ok((
                    false,
                    LuaValue::String(lua.create_string(error.to_string())?),
                )),
            }
        })?;
        let (sdk, invoke): (Table, Function) = lua
            .load(include_str!("sdk.lua"))
            .set_name("@sdk.lua")
            .call((id, rpc))?;
        let budget = Rc::new(Cell::new(TICKS));
        let remaining = budget.clone();
        lua.set_hook(
            HookTriggers::new().every_nth_instruction(10_000),
            move |_, _| {
                if remaining.get() == 0 {
                    return Err(mlua::Error::runtime("Plugin instruction limit exceeded"));
                }
                remaining.set(remaining.get() - 1);
                Ok(VmState::Continue)
            },
        )?;
        let module: Table = source(&lua, &root, entry)?.call(())?;
        let activate: Function = module.get("activate")?;
        let deactivate: Option<Function> = module.get("deactivate")?;
        budget.set(TICKS);
        activate.call::<()>(sdk)?;
        Ok(Self {
            lua,
            budget,
            invoke,
            deactivate,
        })
    }

    pub fn invoke(&self, id: &str, payload: &Value) -> Result<Value> {
        self.budget.set(TICKS);
        let value: LuaValue = self.invoke.call((id, from_json(&self.lua, payload)?))?;
        let mut capacity = MAX_MESSAGE_BYTES;
        to_json(value, 0, &mut capacity)
    }

    pub fn deactivate(self, reason: &str) -> Result<()> {
        self.budget.set(TICKS);
        if let Some(deactivate) = self.deactivate {
            deactivate.call::<()>(reason)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests;
