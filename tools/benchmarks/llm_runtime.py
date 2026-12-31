"""Compare release Rust prompt/stream timings with an independent legacy tree.

An old checkout runs its own benchmark in a fresh interpreter. New checkouts
need cargo build --manifest-path native/chat/Cargo.toml --release -p pet-agent
--example agent_probe. All timed loops run inside the probe.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--samples", type=int, default=31)
    parser.add_argument("--probe", type=Path)
    options = parser.parse_args()
    if not 1 <= options.samples <= 10000:
        parser.error("--samples must be in [1, 10000]")
    root = options.root.resolve(strict=True)
    if (root / "bandori_llm/llm_manager.py").is_file():
        legacy = (root / "tools/benchmarks/llm_runtime.py").resolve(strict=True)
        if legacy.samefile(__file__):
            parser.error("The baseline must be a different checkout")
        subprocess.run([sys.executable, legacy, "--root", root, "--samples", str(options.samples)],
                       cwd=root, check=True)
        return
    directory = Path(os.getenv("CARGO_TARGET_DIR") or root / "native/chat/target")
    program = options.probe or directory / "release/examples" / ("agent_probe.exe" if os.name == "nt" else "agent_probe")
    program = program.resolve(strict=True)
    reply = subprocess.run([program, root], input=json.dumps(["bench", options.samples]) + "\n",
                           capture_output=True, text=True, encoding="utf-8", check=True, timeout=600)
    result = json.loads(reply.stdout)
    if result["samples"] != options.samples:
        raise RuntimeError("Unexpected probe sample count")
    result.update(backend="pet-agent", probe=str(program))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
