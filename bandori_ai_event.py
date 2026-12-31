"""Compatibility launcher for the native bandori-ai-event executable."""
from bandori_tools.agent_cli import launch


def main() -> int:
    return launch("bandori-ai-event")


if __name__ == "__main__":
    raise SystemExit(main())
