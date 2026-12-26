"""Build the standalone Slint hosts in the native/chat workspace for every release."""

import json
from pathlib import Path
import subprocess


def build_chat(root: Path, *, target: str | None = None) -> Path:
    return _build_host(root, "bandori-chat", target)


def build_radial(root: Path, *, target: str | None = None) -> Path:
    return _build_host(root, "bandori-radial", target)


def _build_host(root: Path, name: str, target: str | None) -> Path:
    """Only package the binary reported by this release build.

    Cargo resolves custom target directories and triples. Searching old build
    trees or using the launcher's development override can pick a stale binary.
    """
    manifest = root / "native" / "chat" / "Cargo.toml"
    args = [
        "cargo", "build", "--release", "--locked", "--manifest-path", str(manifest),
        "-p", name, "--bin", name, "--message-format=json-render-diagnostics",
    ]
    if target:
        args.extend(["--target", target])
    result = subprocess.run(args, cwd=root, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    binaries = []
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event.get("reason") != "compiler-artifact" or not event.get("executable"):
            continue
        artifact = event["target"]
        if artifact["name"] == name and "bin" in artifact["kind"]:
            binaries.append(root / event["executable"])
    if len(binaries) != 1 or not binaries[0].is_file():
        raise RuntimeError(f"Expected one {name} release binary from {manifest}, got {binaries}")
    return binaries[0]
