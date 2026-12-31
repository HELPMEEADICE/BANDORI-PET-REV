# Plugin host policy and state

The [Rust runtime](rust-native-migration/ARCHITECTURE.md) starts at `BandoriPet`.
The historical Qt supervisor has been removed. For the current worker
lifecycle and acceptance evidence, see [plugin migration](rust-native-migration/PLUGINS.md).

[pet-plugin-core](../native/pet_backend/crates/pet-plugin-core/src/lib.rs)
runs in the host. It has no dependency on Qt, PyO3, worker processes or a
network client. The host supplies platform, architecture and app version
to the manifest parser. Python tools use the same parser through their bridge.
The package crate uses the same parser and policy
when installing or enabling a release. Version constraints use PEP 440.
An empty host version requests metadata inspection without compatibility
checks. Installation and activation must supply the actual host version.

## Runtime ownership

```mermaid
stateDiagram-v2
    [*] --> Stopped
    Stopped --> Starting: start
    Starting --> Ready: worker activation
    Starting --> Stopping: stop
    Ready --> Stopping: stop
    Starting --> Stopped: failed launch or exit
    Ready --> Stopped: unexpected exit
    Stopping --> Stopped: finish
```

The enabled flag persists across sessions. The Rust supervisor in
[pet-plugin-host](../native/pet_backend/crates/pet-plugin-host/src/process.rs)
owns the child handles, deadlines and control channels. It discards
stale replies from replaced instances. Reload stops the previous worker
before starting its replacement. An exception and its own process exit
count once. Independent restarts each count toward the limit of three
faults in ten minutes.

The host verifies the handshake credential and binds the transport handle
to a role and an identity in Sessions. Subsequent calls derive the plugin
ID from that binding. An authenticated replacement invalidates the previous
plugin session. A worker retiring during an update can still save storage,
unsubscribe and release references. It cannot register a fresh session or
use incoming grants. Disconnect removes the binding. Component sessions
use separate service owners and may act for enabled native plugins.
Native Python code is trusted code. The host still checks the component's
identity and operation for each RPC. Direct access to another process's
private Rust objects is unavailable. A Python process with the user's
filesystem access is outside the scope of the RPC permission model.

## Grants and routing

1. Compare proposed managed grants with manifest permissions. List items
   must occur in the declaration with the same JSON type. An empty grant
   removes access.
2. Check the current grants on each privileged request. Dotted names,
   parent booleans, lists and wildcards follow the SDK v1 rules. An event
   also needs an allowed case-sensitive name pattern for its operation.
   HTTP(S) origin rules compare scheme, hostname and effective port. A
   wildcard subdomain excludes the bare domain. Reject ambiguous URLs
   containing credentials, backslashes, escaped authority text or port zero.
3. Resolve service handlers in descending priority order, then by owner.
   The full chain contributes required permissions, including handlers
   behind an override. Event snapshots sort by descending priority, then
   plugin and subscription ID. The Python adapter maps opaque handles to
   live callbacks and invokes them after releasing registry access. Callback
   exceptions, patching and cancellation operate on that snapshot.
4. Scope contribution IDs to kind and owner. A lookup without an owner
   returns no result when multiple owners have the same ID. Removing a
   plugin releases its callback handles and owned entries.

## Files and recovery

- Relative paths start in the plugin data directory. Resolve existing
  ancestors, including links, before comparing component boundaries with the
  data directory and approved read or write roots. Plugin data directories,
  temporary directories and storage files reject redirected paths, including
  Windows reparse points. Manifest entrypoints reject drive paths, alternate
  streams, NUL and parent traversal on all platforms. These checks do not
  prevent an external writer from replacing a path between validation and use.
- Storage uses the existing UTF-8 JSON object and accepts a leading BOM.
  A per-plugin lock in the data root serializes updates. The host writes a
  same-directory temporary file, syncs it and replaces the destination.
  Keys contain 1 to 128 Unicode characters. The 1 MiB limit includes pretty
  printing. A missing file reads as an empty object. Invalid contents return
  storage_corrupt. Read failures return storage_read_error. Back up and repair
  the affected storage.json before retrying. Neither error initializes the file.
- State uses plugins.json and the existing plugins.json.lock. The file lock
  times out after ten seconds. The host preserves extra state fields and
  uses an atomic replacement. To bound memory, state is limited to 128 MiB.
  Both state and storage reject writes beyond 127 nested containers so
  the JSON reader can reopen them. Keep a backup before manual recovery.
- A network response larger than the inline limit uses a temporary handle
  bound to one plugin. Each read returns at most 512 KiB. References expire
  after ten minutes. Release handles after use. The host permits up to 64
  outstanding responses per plugin to bound open files and reclaims the
  handles on cleanup.

## Verification

Run from native/pet_backend with the workspace toolchain.

```sh
cargo test --locked -p pet-plugin-core
cargo clippy --locked -p pet-plugin-core --all-targets -- -D warnings
cargo run --locked --release -p pet-plugin-core --example core_benchmark
```

[Windows results](benchmarks/core-rust-windows.json) report the median per
operation from seven batches after 100 warmup calls. Each batch uses
100,000 permission checks or 10,000 manifest parses or routing snapshots.
The benchmark includes JSON decoding for manifests and allocation of the
ordered event handles. Python object conversion and callback execution are
outside these timings.
