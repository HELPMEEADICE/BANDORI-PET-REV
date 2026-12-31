"""Compatibility launcher for the native bandori-codex-runner executable."""
from bandori_tools.agent_cli import launch


def main() -> int:
    return launch("bandori-codex-runner")


if __name__ == "__main__":
    raise SystemExit(main())
