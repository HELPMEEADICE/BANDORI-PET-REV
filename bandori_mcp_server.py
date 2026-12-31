"""Compatibility launcher for the native bandori-mcp-server executable."""
from bandori_tools.agent_cli import launch


def main() -> int:
    return launch("bandori-mcp-server")


if __name__ == "__main__":
    raise SystemExit(main())
