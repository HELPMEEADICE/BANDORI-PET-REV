"""Compatibility launcher for the native filesystem-mcp-server executable."""
from bandori_tools.agent_cli import launch


def _read_text_file(path, max_chars):
    """Legacy direct API. The native reader enforces the configured root and limit."""
    import json
    from pathlib import Path
    import subprocess
    from bandori_tools.agent_cli import program

    target = Path(path).resolve(strict=True)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "read_text_file", "arguments": {"path": target.name, "max_chars": max_chars}}}
    reply = subprocess.run(
        [str(program("filesystem-mcp-server")), str(target.parent)],
        input=(json.dumps(request) + "\n").encode("utf-8"),
        stdout=subprocess.PIPE, check=True, timeout=10,
    )
    result = json.loads(reply.stdout)["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        raise OSError(text)
    return text


def main() -> int:
    return launch("filesystem-mcp-server")


if __name__ == "__main__":
    raise SystemExit(main())
