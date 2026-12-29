"""Build Python extensions together with Cargo. Omit names to build all extensions."""
import argparse

if __package__:
    from .build_ipc import Extension, build_many
else:
    from build_ipc import Extension, build_many


NAMES = ("ipc", "db", "audio", "config", "scheduler", "process", "update", "plugin", "llm", "mcp", "screen")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--target", help="Cargo target; must match this Python interpreter")
    parser.add_argument("names", nargs="*", metavar="NAME", help=", ".join(NAMES))
    args = parser.parse_args(argv)
    names = args.names or NAMES
    for name in names:
        if name not in NAMES:
            parser.error(f"unknown extension: {name}")
    extensions = [Extension(f"pet-{name}-python", f"_pet_{name}", f"rust-pet-{name}") for name in names]
    build_many(extensions, release=not args.debug, target=args.target)


if __name__ == "__main__":
    main()
