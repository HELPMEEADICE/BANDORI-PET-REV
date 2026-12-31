"""Build the locked native programs and real peers used by pytest, without launching the app.

Requires an initialized Neocari submodule, the wasm32-unknown-unknown Rust
target and an environment with the project's Python dependencies. This
script is for developers and CI only. No application imports or config I/O.
"""
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
BACKEND = "native/pet_backend/Cargo.toml"
CHAT = "native/chat/Cargo.toml"


def commands():
    def build(manifest, *packages, examples=()):
        return [
            "cargo", "build", "--manifest-path", manifest, "--locked",
            *(arg for name in packages for arg in ("-p", name)),
            *(arg for name in examples for arg in ("--example", name)),
        ]

    yield build(BACKEND, "bandori-host", "bandori-pet-native", "pet-assets",
                "bandori-wasm-worker", "bandori-lua-worker")
    yield build(BACKEND, "bandori-host", "pet-plugin-host", "pet-ipc", "pet-behavior",
                examples=("runtime_peer", "plugin_test_host", "ipc_peer", "router_load", "level_peer", "music_trace"))
    yield build(CHAT, "pet-agent-cli")
    yield build(CHAT, "chat-services", "pet-agent", examples=("llm_probe", "agent_probe"))
    yield [*build("examples/plugins/wasm_managed/Cargo.toml"), "--target", "wasm32-unknown-unknown", "--release"]
    yield [sys.executable, "tools/build_extensions.py", "--debug", "--side-by-side"]


def main():
    for command in commands():
        print("Building", *command, flush=True)
        subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
