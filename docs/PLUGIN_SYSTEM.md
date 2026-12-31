# BandoriPet plugin system

BandoriPet exposes plugin API 1.0. Plugins are installed from a directory, a
`.bdplugin` ZIP, or a public HTTP/HTTPS URL. There is no market and updates are never
installed silently.

Source builds require `python tools/build_plugin.py` before importing the SDK.
Frozen releases include the extension. See [build and migration](rust-plugin-migration.md),
[host policy](rust-plugin-core.md), [RPC v1](rust-plugin-rpc.md) and
[package transactions](rust-plugin-package.md). No existing installation needs to be reimported.
The Rust runtime starts without Qt or Python. Only the settings window, SDK,
inspection of Python sources and Python extensions require the Python bindings.
The Rust supervisor owns installation tokens, grants, registrations and worker
lifetimes. See [migration evidence](rust-native-migration/PLUGINS.md).

## Execution modes

- `managed` supports Python, Lua and [WebAssembly](#webassembly-plugins). Each
  plugin runs in a dedicated process and reaches the application through
  permission-checked JSON RPCs. Python uses `plugin_worker`, Lua uses
  `bandori-lua-worker` with LuaJIT (standard Lua 5.1 on Linux ARM64 to enforce
  memory limits), and WebAssembly uses `bandori-wasm-worker`. For portability,
  avoid LuaJIT-specific extensions such as the `bit` library.
  Managed
  Python blocks common direct imports and operations, but this is defense in depth,
  not an adversarial Python sandbox.
- `native` supports Python. Settings extensions share the settings process.
  Other enabled targets run in dedicated compatibility processes with
  authenticated adapters for the corresponding Rust services. Only install
  trusted code. Native extensions have normal OS-level user privileges.
  Enable, disable, update and rollback take effect after the component restarts.

Start the application with `--safe-mode` to suppress all third-party managed and native
plugins. `BANDORI_PET_PLUGIN_HOME` overrides the platform user-data plugin directory.

## Package manifest

The package root must contain `plugin.json`:

```json
{
  "schema_version": 1,
  "id": "com.example.plugin",
  "name": "Example",
  "version": "1.0.0",
  "api": ">=1.0,<2.0",
  "app": ">=3.1.4,<4.0",
  "language": "python",
  "execution": "managed",
  "entrypoints": {"worker": "main.py"},
  "permissions": {},
  "platforms": ["windows", "macos", "linux"],
  "update_url": "https://example.com/update.json"
}
```

Managed packages have exactly one `worker` entrypoint. Its extension must match
the language (`.py`, `.lua` or `.wasm`). Native Python packages
use one or more of `main`, `pet`, `chat`, `settings`, and `radial`. Vendored Python
source belongs in `vendor/`. Managed packages reject Python or Lua bytecode
and native extensions.

Package limits are 256 MiB compressed, 1 GiB expanded, 20,000 files, and 256 MiB per
file. Archive paths are normalized and checked for traversal, symlinks, reserved names,
Unicode/case collisions, and size expansion before extraction.

## Lifecycle and SDK

### Python and Lua

```python
def activate(ctx):
    ctx.log.info("started")

def deactivate(reason):
    pass
```

Lua returns a table with `activate(ctx)` and optional `deactivate(reason)`. Lua calls
SDK methods with dot syntax, for example `ctx.storage.set("key", value)`.

Python and Lua plugins use the following `ctx` methods. WebAssembly plugins
use the same capabilities through [`bandori.call`](#calling-the-host).

- `events.on(name, callback, priority=0)`, `off(id)`, `emit(name, payload)`
- `services.call(name, payload)`, `call_next(name, payload)`,
  `register(name, handler, ...)`, `unregister(...)`
- `commands.register(spec, handler)` and `tools.register(spec, handler)`
- `ui.register(spec)`, `update(id, patch)`, `remove(id)`
- `storage.get/set/delete/keys`
- `network.request({method, url, headers, body/body_base64})` for GET, HEAD, POST,
  PUT, PATCH, and DELETE
- `filesystem.read_text/write_text/list`
- `temporary.read/release` for authorized large-response references
- `log.debug/info/warning/error`

### Events, services and commands

Before-events run serially by descending priority, then plugin ID and subscription ID.
A handler may return `{"action":"continue","patch":{...}}`,
`{"action":"cancel","reason":"..."}`, or `null`. Patches use JSON merge-patch
semantics. Interactive hooks time out after 500 ms; commands, tools, services and
providers time out after 10 seconds. Three faults within ten minutes trip the circuit
breaker and disable the plugin.

API 1.0 defines the event families below. Their availability depends on the
emitting component. The desktop integration currently routes application,
configuration service, pet click, chat message, tray, radial, chat action and
declared settings controls. A declaration alone does not cause events to fire.

- `app.started`, `app.shutdown`, `config.write.before`, `config.written`
- `settings.apply.before` is reserved. The desktop settings editor does not send its full draft to plugins.
- `pet.click.before`, `pet.clicked`, `pet.motion.before`, `pet.motion.started`,
  `pet.position.changed`
- `chat.message.before`, `chat.message.sent`, `llm.prompt.before`,
  `llm.request.before`, `llm.response.before`, `llm.response.received`
- `chat.message.received`, `tts.request.before`, `tts.audio.ready`,
  `tts.playback.finished`, `asr.request.before`, `asr.result.before`,
  `asr.result.received`
- `tray.action.before`, `tray.action`, `radial.action.before`, `radial.action`,
  `chat.action.before`, `chat.action`, `pet.overlay.action.before`,
  `pet.overlay.action`, `ui.changed`

Core services currently include `app.info`, `config.get`, `config.set`, `app.quit`,
`windows.open_chat`, `windows.open_settings`, `pet.reload`, `pet.info`,
`pet.motion.play`, `pet.expression.set`, `pet.position.set`, `pet.visibility.set`,
`chat.info`, `chat.send`, `chat.message.local`, `chat.interrupt`, and `settings.info`.
Component services are available whenever that component process is running.

Commands declare `name` and/or `triggers`; the chat window invokes their handler with
`text`, `arguments`, `character`, and `group`. Registered services are priority ordered
and can replace a lower-priority core/provider implementation. A wrapper calls
`ctx.services.call_next` to delegate to the next implementation in that priority chain.

## WebAssembly plugins

Use a core wasm32 binary and set these fields in `plugin.json`.

```json
{
  "language": "wasm",
  "execution": "managed",
  "entrypoints": {"worker": "main.wasm"}
}
```

Keep the required identity and compatibility fields shown in the
[package manifest](#package-manifest). The Rust worker uses `wasmi` to
validate and execute the module. It provides
no WASI, JavaScript, Python, environment access or direct operating system
imports. A guest can request services, files and network access through the
same supervisor that checks grants for other managed plugins.

### Build and install the Rust example

Start in the repository root. Packaged applications include the host worker.
For a source checkout, build the host once and repeat after changing it.

```sh
cargo build --release --manifest-path native/pet_backend/Cargo.toml -p bandori-wasm-worker --locked
```

Only plugin authors need the wasm32 target. The [example crate](../examples/plugins/wasm_managed)
is a standalone `cdylib`. Its [ABI adapter](../examples/plugins/wasm_managed/src/abi.rs)
handles memory ownership and JSON. Its [plugin code](../examples/plugins/wasm_managed/src/lib.rs)
subscribes to `chat.message.before` and registers `/wasmhello`.

```sh
rustup target add wasm32-unknown-unknown
cargo build --manifest-path examples/plugins/wasm_managed/Cargo.toml --target wasm32-unknown-unknown --release --locked
```

Create a package directory containing just the [manifest](../examples/plugins/wasm_managed/plugin.json)
and the compiled binary renamed to `main.wasm`. These commands assume the
default Cargo target directory.

**PowerShell**

```powershell
$guest = "examples/plugins/wasm_managed"
New-Item -ItemType Directory -Force "$guest/target/package" | Out-Null
Copy-Item "$guest/plugin.json" "$guest/target/package/plugin.json"
Copy-Item "$guest/target/wasm32-unknown-unknown/release/wasm_managed.wasm" "$guest/target/package/main.wasm"
```

**macOS and Linux**

```sh
guest=examples/plugins/wasm_managed
mkdir -p "$guest/target/package"
cp "$guest/plugin.json" "$guest/target/package/plugin.json"
cp "$guest/target/wasm32-unknown-unknown/release/wasm_managed.wasm" "$guest/target/package/main.wasm"
```

In **Settings → Plugin management → Install a plugin**, select
`examples/plugins/wasm_managed/target/package`. Review the permissions and
enable the plugin. An outgoing message gets the suffix ` [WASM plugin]`.
Enter `/wasmhello` twice to see `Hello from WASM #1` and `Hello from WASM #2`
on a fresh install. The counter persists across restarts. For distribution,
zip the two files at the archive root and use the `.bdplugin` extension.
Exclude build products and the surrounding source tree.

### ABI for plugin API 1.0

Export these names from the module. All pointers are byte offsets in guest
linear memory. JSON is UTF-8 without a trailing NUL. Lengths count bytes.

| Export | Type | Contract |
| --- | --- | --- |
| `memory` | wasm32 linear memory | Contains the input and output buffers. |
| `bandori_alloc` | `(i32) -> i32` | Allocate the requested number of bytes and return a writable pointer. |
| `bandori_handle` | `(i32, i32) -> i64` | Read the input pointer and length. Return a separate output buffer packed as `(u64(ptr) << 32) \| u64(len)`. |
| `bandori_free` | `(i32, i32) -> ()` | Release the given pointer and its original allocation length. |

For each call the worker allocates and writes the input, invokes the handler,
copies the JSON result, then frees the output and input in that order.
The two allocations must stay live and disjoint until freed. The same module
instance receives all messages until shutdown or a fatal error.

| Input to `bandori_handle` | Expected JSON result |
| --- | --- |
| `{"type":"activate","plugin_id":"com.bandoripet.example.wasm"}` | Register callbacks and return `null` once ready. |
| `{"type":"callback","callback_id":"chat","payload":{"text":"Hi"}}` | Return a direct callback result, e.g. `{"action":"continue","patch":{"text":"Hi!"}}`. Notifications ignore the result. |
| `{"type":"deactivate","reason":"disabled"}` | Finish cleanup and return `null`. |

### Calling the host

The only optional import is `bandori.call` with signature
`(request_ptr: i32, request_len: i32, output_ptr: i32, capacity: i32) -> i32`.
The guest owns both buffers for this synchronous call. Pass one request
object, then read exactly the returned number of bytes from the output.
The Rust example sends this request during activation.

```json
{
  "method": "events.subscribe",
  "params": {"event": "chat.message.before", "subscription_id": "chat", "priority": 10}
}
```

Success returns a `result` field, for example `{"result":{"ok":true}}`.
An RPC failure returns an error object such as
`{"error":{"code":"permission_denied","message":"...","data":null}}`.
The `data` field is optional. Handle errors before using the result. For
example, a successful `storage.get` with `null` means a missing or null value,
while `storage_corrupt` means the read failed. The worker handles authentication,
message framing and plugin identity.

Supply an object for `params`, including `{}` for calls without arguments.
Choose unique, plugin-local `subscription_id` and `registration_id` strings
of 1–128 UTF-8 bytes. The worker scopes IDs to the plugin and returns the
original string in `callback_id`. Use the same ID when unregistering.

| Method | Fields in `params` |
| --- | --- |
| `events.subscribe` / `events.unsubscribe` | `subscription_id`, plus `event` and optional `priority` when subscribing |
| `events.emit` | `event`, `payload` |
| `services.call` / `services.call_next` | `service`, `payload` |
| `services.register` / `services.unregister` | `name`, plus `registration_id` and optional `permission` and `priority` when registering |
| `commands.register` / `tools.register` | `registration_id`, `spec` |
| `commands.unregister` / `tools.unregister` | `registration_id` |
| `ui.register` / `ui.update` / `ui.remove` | `spec` with an `id` for registration, `component_id` and `patch` for updates, `component_id` for removal |
| `storage.get` / `storage.set` / `storage.delete` / `storage.keys` | `key` for single-key operations, also `value` for writes. Use `{}` for keys. |
| `network.request` | `url` and optional `method`, `headers`, `body` or `body_base64` |
| `filesystem.read_text` / `filesystem.write_text` / `filesystem.list` | `path`, optional `encoding` for text, `text` for writes |
| `temporary.read` / `temporary.release` | `reference` and optional `offset` and `size` for reads |
| `log.write` | `level`, `message` |

### Limits and diagnostics

- Installation and startup both validate the module, imports, memory and export
  signatures. A WebAssembly `start` section is prohibited. Validation runs no
  guest code. To check an unpacked plugin locally, run
  `native/pet_backend/target/release/bandori-wasm-worker --validate PATH_TO_PACKAGE main.wasm`
  (append `.exe` to the program name on Windows).
- The module file limit is 16 MiB. Each worker allows one linear memory of
  up to 64 MiB and one table of up to 65,536 elements. Each invocation gets
  20 million wasmi fuel units and up to 64 host calls including logging.
- Each ABI buffer and each complete RPC frame has a 2 MiB limit. Leave room
  for the RPC envelope. The example reserves 2 MiB for host replies. A short
  output buffer traps after the host operation may already have taken effect.
- Callbacks run serially. A synchronous call back into a worker waiting on the
  host fails with `plugin_busy`. Use `services.call_next` in service wrappers.
  During replacement or permission changes, the outgoing worker retains
  logging, private storage and cleanup operations only.
- Invalid pointers, malformed JSON, traps and exhausted fuel stop the worker.
  Check the installation report for `INVALID_WASM` and the plugin data
  directory's `logs/<plugin-id>.log` for runtime errors. Rebuild a missing
  worker in source checkouts. Frozen installations need the executable beside
  the launcher.

To run the host tests, use `cargo test --manifest-path native/pet_backend/Cargo.toml -p bandori-wasm-worker --locked`.
After building both the worker and example, run
`python -m pytest tests/test_wasm_plugins.py -q` to exercise installation,
callbacks, permission errors and rollback with the real supervisor.

## Declarative UI

`ui.register` accepts `schema_version: 1`. Current locations are `settings_page`,
`tray`, `radial_menu`, `chat_action`, and `pet_overlay`. A settings page has `title`,
optional `description`, and `children`.
Supported control types are `group`, `text`, `switch`, `number`, `select`, `color`,
`file`, and `button`. Changes emit `ui.changed` with plugin/component/control IDs and
the JSON value. Radial items accept `label`, `glyph`, RGB `color`, and `enabled`.

The desktop controller collects `radial_menu` contributions on each open. It calls
`radial.action.before` with `action` and `character` before dispatch. A plugin
can cancel the action or patch the action name. The original character remains
the recipient. Plugin actions have the form `plugin:<plugin_id>:<item_id>` and
trigger `radial.action`.

Enabled native Python `radial` entrypoints load once in the radial extension process. The shared Rust menu does not load Python. `host.controller(payload)` and
`host.objects["show_payload"](payload)` accept menu data. Set `character_id`
for multi-pet sessions and provide an `items` array with `action` and the fields
above. Call `host.objects["close_menu"](character_id)` to dismiss that menu.
The former `attach_menu(QWidget)` hook has no Qt window to replace. Use the
declarative radial contribution API or send structured menu data instead.

Native Python receives `activate_native(host)`. `host.api` is the regular SDK and
`host.application` is the local Python application. The main component exposes
`host.controller.call`, a transactional configuration view, model metadata,
independent IPC readers and tray actions through `host.objects`. A pet extension
receives a window adapter for visibility operations. Python monkey patches affect
only the extension process. A returned callable or `deactivate_native(reason)`
performs cleanup. A settings extension can register a factory with
`host.register_widget_factory("settings_page", factory)`. It receives the parent
widget and returns a process-local `QWidget`.

## Permissions

Permissions default to denied. Common declarations are:

```json
{
  "events": {"observe": true, "intercept": true, "emit": true},
  "config": {"read": true, "write": true},
  "pet": {"read": true, "control": true},
  "chat": {"read": true, "send": true, "write": true, "control": true},
  "commands": {"register": true},
  "services": {"register": true},
  "llm": {"tools": true},
  "ui": {"settings_page": true, "radial_menu": true},
  "network": {"origins": ["https://api.example.com", "https://*.example.org"]},
  "filesystem": {"read": ["$PLUGIN_DATA"], "write": ["$PLUGIN_DATA"]}
}
```

Private JSON storage needs no permission and is limited to 1 MiB. A missing file
initializes as an empty object. All storage operations fail with `storage_corrupt`
for invalid JSON, invalid UTF-8, or a non-object JSON root, and with
`storage_read_error` for read I/O failures (`data.errno` retains the OS error number).
These errors propagate through the SDK and RPC; `get()` defaults never hide
failed reads. Existing bytes are preserved without automatic
repair or reset. Error messages do not include storage contents.

Network traffic is restricted to public HTTP(S), revalidates DNS and every redirect, strips credentials on
cross-origin redirects, and has a 16 MiB response limit. Responses above 1 MiB use a
ten-minute authorized temporary reference with 512 KiB chunk reads. Text filesystem
operations have a 2 MiB limit. Native manifests are
intent documentation only and cannot constrain native code.

Settings and configuration events replace private values with opaque markers.
The Rust host checks the requested and effective operation, including results
from hooks. `config.write` permits scalar presentation preferences listed in
[`policy.rs`](../native/pet_backend/crates/pet-plugin-host/src/policy.rs).
The same rules cover every entry in native configuration patches, including
the expected values used for conflict detection. An unauthorized change rejects
the whole patch. Users control credentials, endpoints, OS and automation
permissions in the settings editor.

Reading private fields via `config.get` requires an explicit `secrets.read`
grant. Unprivileged profile and MCP server queries retain public metadata and
mask nested credentials, URLs and launch parameters. The native controller
returns the public view. Native code still runs with the user's OS privileges.
Install only trusted native extensions.

`ipc.raw` permits single-line broadcasts on custom topics such as
`org.example.status`. The host reserves application control topics, including
`NATIVE_CONTROL`, `SETTINGS` and `SHUTDOWN`. Use typed services for application
operations. The native main extension can query the `peers` snapshot and use its
local `lock`. The runtime keeps private queue handles and its session identifier.

## Scan and signing

Every install/update performs structural, Python AST, Lua lexical, binary, encoded
payload, secret, URL, and declared-vs-inferred permission checks. Reports contain the
scanner version, package SHA-256, severity, rule, file, line, evidence, inferred
permissions, and remediation. Managed high-risk boundary bypasses block activation;
authors must remove them or explicitly publish a native Python plugin.

For WebAssembly, the scanner checks the binary and ABI. It cannot infer the
capabilities a compiled module will request at runtime. Review the declared
permissions even when the scan lists no findings.

Signed packages contain:

- `META-INF/files.json`: canonical JSON with `algorithm: sha256`, publisher, and a map
  of every non-signature payload path to its SHA-256.
- `META-INF/public_key.ed25519`: raw/base64/PEM Ed25519 public key.
- `META-INF/signature.ed25519`: raw or base64 signature over the exact `files.json`
  bytes.

An incomplete or invalid signature blocks installation. Unsigned packages can be
installed only after a warning. Once the user trusts a publisher fingerprint, a broken
signature cannot be bypassed.

An update descriptor is HTTPS JSON containing `id`, `version`, `package_url`, and
`sha256`. Checking is read-only; installation repeats download, signature, scan,
permission review, and explicit confirmation. The previous version remains available
for rollback, while uninstall retains `data/<plugin-id>` unless the user explicitly
requests deletion.

## Examples

For Rust, follow [Build and install the Rust example](#build-and-install-the-rust-example).
For Python and Lua, see `examples/plugins/python_managed`, `examples/plugins/lua_managed`, and
`examples/plugins/python_native`. Install those directories from Settings → Plugin
management. The Python and Lua managed examples add settings and radial UI, alter outbound chat,
register a command, trigger a pet action, and persist state. The native example demonstrates overriding a method on the pet window adapter.
