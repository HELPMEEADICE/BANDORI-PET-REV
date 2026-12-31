"""Compatibility CLI for the native Neocari pet executable.

The application launches Rust directly. This entry point is retained for tools
that invoke pet_process.py; it never imports QApplication, OpenGL or Lua.
"""
import argparse
import os

from bandori_core.native_pet import native_program_and_args
from bandori_core.process_utils import app_base_dir


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run an isolated Neocari pet")
    parser.add_argument("--character", required=True)
    parser.add_argument("--costume", required=True)
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--model-format", default="")
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--group-characters", default="")
    parser.add_argument("--parent-pid", type=int, default=os.getppid())
    parser.add_argument("--root")
    parser.add_argument("--config")
    parser.add_argument("--assets-root")
    args = parser.parse_args(argv)
    program, arguments = native_program_and_args(
        args.assets_root or app_base_dir(), args.character, args.costume, args.model_path,
        index=args.index, parent_pid=args.parent_pid, data_dir=args.root, config_path=args.config,
    )
    os.execv(program, [program, *arguments])


if __name__ == "__main__":
    main()
