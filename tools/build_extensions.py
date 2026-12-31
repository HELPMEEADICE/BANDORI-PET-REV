"""Build Python extensions together with Cargo. Omit names to build all extensions."""
import argparse

if __package__:
    from .build_ipc import Extension, build_many
else:
    from build_ipc import Extension, build_many


NAMES = ("ipc", "db", "audio", "config", "scheduler", "process", "update", "plugin", "llm", "mcp", "screen")
RUNTIME_NAMES = tuple(name for name in NAMES if name not in {"audio", "screen"})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--runtime-only", action="store_true", help="exclude developer-only test bindings")
    parser.add_argument("--side-by-side", action="store_true",
                        help="install to an interpreter-specific development directory without replacing source DLLs")
    parser.add_argument("--target", help="Cargo target; must match this Python interpreter")
    parser.add_argument("names", nargs="*", metavar="NAME", help=", ".join(NAMES))
    args = parser.parse_args(argv)
    available = RUNTIME_NAMES if args.runtime_only else NAMES
    names = args.names or available
    for name in names:
        if name not in available:
            parser.error(f"unknown extension: {name}")
    extensions = [Extension(f"pet-{name}-python", f"_pet_{name}", f"rust-pet-{name}") for name in names]
    build_many(extensions, release=not args.debug, target=args.target, side_by_side=args.side_by_side)


if __name__ == "__main__":
    main()
