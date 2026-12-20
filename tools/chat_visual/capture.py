"""Capture synthetic chat scenes with the Rust/Slint example in isolated processes."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slint", required=True, type=Path, help="Built chat-ui capture example executable")
    results = ROOT / "test-results" / "chat-visual"
    parser.add_argument("--output", type=Path)
    parser.add_argument("--scales", nargs="+", type=int, default=[100, 125, 150])
    parser.add_argument("--themes", nargs="+", choices=["light", "dark"], default=["light", "dark"])
    parser.add_argument("--interactions", action="store_true", help="Capture message clicks, streaming and context menus")
    args = parser.parse_args(argv)
    if any(scale <= 0 for scale in args.scales):
        parser.error("Display scale must be a positive percentage")

    executable = args.slint.resolve()
    output = (args.output or results / ("interactions" if args.interactions else "slint")).resolve()
    reference = (results / "qt").resolve()
    for scale in args.scales:
        for theme in args.themes:
            out = output / f"{scale}-{theme}"
            if out.resolve().is_relative_to(reference):
                parser.error("Choose a capture destination outside the archived reference tree")
            with tempfile.TemporaryDirectory(prefix="chat-visual-") as temp:
                env = dict(
                    os.environ,
                    SLINT_BACKEND="winit-femtovg-wgpu",
                    SLINT_SCALE_FACTOR=str(scale / 100),
                    BANDORI_PET_DATA_DIR=temp,
                )
                command = [str(executable), str(out), theme]
                if args.interactions:
                    command.append("--interactions")
                subprocess.run(command, cwd=temp, env=env, check=True)
                print(out)


if __name__ == "__main__":
    main()
