"""Build the Rust chat host in its own Cargo workspace for every release."""

import json
from pathlib import Path
import subprocess


def build_chat(root: Path, *, target: str | None = None) -> Path:
    """Only package the binary reported by this release build.

    Cargo resolves custom target directories and triples. Searching old build
    trees or using the launcher's development override can pick a stale binary.
    """
    manifest = root / "native" / "chat" / "Cargo.toml"
    args = [
        "cargo", "build", "--release", "--locked", "--manifest-path", str(manifest),
        "-p", "bandori-chat", "--bin", "bandori-chat", "--message-format=json-render-diagnostics",
    ]
    if target:
        args.extend(["--target", target])
    result = subprocess.run(args, cwd=root, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    binaries = []
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event.get("reason") != "compiler-artifact" or not event.get("executable"):
            continue
        target = event["target"]
        if target["name"] == "bandori-chat" and "bin" in target["kind"]:
            binaries.append(root / event["executable"])
    if len(binaries) != 1 or not binaries[0].is_file():
        raise RuntimeError(f"Expected one bandori-chat release binary from {manifest}, got {binaries}")
    return binaries[0]
