"""Stress real Rust plugin process trees in a disposable directory.

Run from the repository root with the native integration binaries built.
The Python driver is outside the measured process tree and never executes
plugin code. Only the bundled Lua and WASM example packages are installed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from plugin_system.paths import plugin_paths
from tests.native_plugin_host import NativeHost, TARGET


def sample(process):
    tree = [process, *process.children(recursive=True)]
    libraries = {
        Path(item.path).name.lower()
        for child in tree
        for item in child.memory_maps(grouped=False)
        if item.path
    }
    if any(name.startswith(("python", "libpython", "qt5", "qt6", "libqt5", "libqt6"))
           for name in libraries):
        raise RuntimeError("Unexpected interpreter or Qt library in native process tree")
    return {
        "names": sorted(child.name() for child in tree),
        "rss": sum(child.memory_info().rss for child in tree),
        "cpu_s": sum(sum(child.cpu_times()[:2]) for child in tree),
        "threads": sum(child.num_threads() for child in tree),
        "handles": sum(child.num_handles() if os.name == "nt" else child.num_fds() for child in tree),
    }


def measure(host, seconds, folder):
    examples = ROOT / "examples/plugins"
    package = folder / "WASM 测试.bdplugin"
    guest = TARGET / "wasm32-unknown-unknown/release/wasm_managed.wasm"
    if not guest.exists():
        guest = examples / "wasm_managed/target/wasm32-unknown-unknown/release/wasm_managed.wasm"
    with zipfile.ZipFile(package, "w") as archive:
        archive.write(examples / "wasm_managed/plugin.json", "plugin.json")
        archive.write(guest, "main.wasm")
    lua = host.install(examples / "lua_managed")
    wasm = host.install(package)
    host.wait_ready(lua)
    host.wait_ready(wasm)
    expected = host.admin("status")
    if set(expected) != {lua, wasm}:
        raise RuntimeError("Unexpected initial registration")
    process = psutil.Process(host.process.pid)
    revision = host.request("chat.snapshot")["revision"]
    commands = host.request("component.contributions.list", {"kind": "commands"})
    command, = [item for item in commands if item["plugin_id"] == wasm]
    start = time.perf_counter()
    previous = start - 60
    count = writes = 0
    latency = []
    while True:
        begin = time.perf_counter()
        text = f"测试 {count}"
        result = host.dispatch_event("chat.message.before", {"text": text})
        latency.append((time.perf_counter() - begin) * 1000)
        if result["errors"] or result["payload"]["text"] != f"{text} [Lua plugin] [WASM plugin]":
            raise RuntimeError("Message lost, rejected or duplicated")
        if count % 10 == 0:
            result = host.request("component.contribution.invoke", {
                "kind": "commands", "id": command["id"], "payload": {"text": "/wasmhello"},
            })
            writes += 1
            if result != {"text": f"Hello from WASM #{writes}"}:
                raise RuntimeError("Inconsistent storage counter")
        count += 1
        now = time.perf_counter()
        if now - previous >= 60 or now - start >= seconds:
            previous = now
            snapshot = host.request("chat.snapshot")
            if (expected != host.admin("status") or host.history("plugin.fault")
                    or snapshot["revision"] != revision or len(snapshot["tools"]) != 1
                    or host.admin("diagnostics")["peers"] != 2):
                raise RuntimeError("Worker restart or registration change")
            print(json.dumps({"elapsed_s": now - start, "messages": count, "writes": writes,
                              **sample(process)}), flush=True)
            if now - start >= seconds:
                break
        time.sleep(max(0.0, 1.0 - (now - begin)))
    latency.sort()
    return {f"p{p}_ms": latency[(count - 1) * p // 100] for p in (50, 95, 99)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=1805)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 86400:
        parser.error("Duration must be between one second and one day")
    with tempfile.TemporaryDirectory(prefix="bandori plugins ") as folder:
        with NativeHost(plugin_paths(Path(folder) / "插件 home")) as host:
            latency = measure(host, args.seconds, Path(folder))
        print(json.dumps({"shutdown": "clean", **latency}), flush=True)


if __name__ == "__main__":
    main()
