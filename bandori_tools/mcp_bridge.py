"""Settings probes and transport adapters for pet-mcp. Chat dispatch lives in Rust."""
import atexit
import json
import os
from pathlib import Path
import re
import shutil
import threading

from bandori_core import _pet_mcp
from bandori_tools.agent_cli import program as _cli_program
from bandori_core.i18n_manager import tr as _tr
from bandori_core.process_utils import app_base_dir

_APP_DIR = Path(app_base_dir()).resolve()


def _server_timeout_seconds(server: dict) -> int:
    try:
        timeout = int(server.get("timeout_seconds", 30) or 30)
    except (TypeError, ValueError, OverflowError):
        timeout = 30
    return max(1, min(3600, timeout))


def test_mcp_servers(config: dict) -> tuple[bool, str]:
    if not _mcp_enabled(config):
        return False, _tr("McpBridge.disabled", default="MCP is disabled in settings.")
    servers = _enabled_servers(config)
    if not servers:
        return False, _tr("McpBridge.no_enabled_servers", default="No enabled MCP servers were found.")

    lines = []
    cancel_event = config.get("_cancel_event")
    ok_count = 0
    warning_count = 0
    fail_count = 0
    for server in servers:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("MCP test cancelled")
        label = str(server.get("label", "") or "mcp")
        transport = str(server.get("transport", "stdio") or "stdio").lower()
        try:
            if transport == "native" and server.get("connector_id"):
                warning_count += 1
                lines.append(_tr(
                    "McpBridge.warn_native_connector",
                    default="[WARN] {label}: connector_id native MCP can only be verified by the provider at request time.",
                    label=label,
                ))
                continue
            if transport == "native":
                url = str(server.get("url", "") or "").strip()
                if not url:
                    warning_count += 1
                    lines.append(_tr(
                        "McpBridge.warn_native_missing_url",
                        default="[WARN] {label}: native MCP has no server URL or connector_id.",
                        label=label,
                    ))
                    continue
                tools = _list_http_tools(server, cancel_event)
            else:
                tools = _list_server_tools(server, cancel_event)
            names = [str(tool.get("name", "") or "") for tool in tools if isinstance(tool, dict)]
            ok_count += 1
            preview = ", ".join(name for name in names[:6] if name)
            suffix = f" ({preview})" if preview else ""
            lines.append(_tr(
                "McpBridge.ok_tools_discovered",
                default="[OK] {label}: discovered {count} tool(s){suffix}.",
                label=label,
                count=len(names),
                suffix=suffix,
            ))
        except Exception as exc:
            fail_count += 1
            lines.append(_tr(
                "McpBridge.fail_server",
                default="[FAIL] {label}: {error}",
                label=label,
                error=_format_mcp_exception(server, exc),
            ))

    success = ok_count > 0 and fail_count == 0
    if success and warning_count:
        lines.append(_tr(
            "McpBridge.warn_provider_verification_count",
            default="[WARN] {count} native connector item(s) require provider-side verification.",
            count=warning_count,
        ))
    return success, "\n".join(lines)


def _mcp_enabled(config: dict) -> bool:
    return isinstance(config, dict) and config.get("llm_mcp_enabled") is True


def _enabled_servers(config: dict) -> list[dict]:
    servers = config.get("llm_mcp_servers", []) if isinstance(config, dict) else []
    if not isinstance(servers, list):
        return []
    return [
        server for server in servers if isinstance(server, dict)
        and server.get("enabled", True) is True
        and server.get("transport", "stdio") in ("stdio", "native", "http")
    ]


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value or "").strip())
    cleaned = cleaned.strip("_")
    return cleaned or "tool"


def _format_mcp_exception(server: dict, exc: Exception) -> str:
    label = _safe_name(server.get("label", "mcp"))
    command = str(server.get("command", "") or "").strip()
    cwd = str(server.get("cwd", "") or os.getcwd())
    detail = str(exc)
    if isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", None) == 2:
        hint = _tr("McpBridge.process_start_hint", default="MCP server process could not be started.")
        if command:
            hint += " " + _tr("McpBridge.command_hint", default="Command: {command}.", command=command)
        if cwd:
            hint += " " + _tr("McpBridge.cwd_hint", default="Working directory: {cwd}.", cwd=cwd)
        if os.name == "nt" and command.lower() in {"npx", "npm", "pnpm", "yarn"}:
            hint += " " + _tr(
                "McpBridge.windows_node_hint",
                default="On Windows, install Node.js/npm and restart the app; if needed, set command to npx.cmd/npm.cmd or the full .cmd path.",
            )
        return _tr(
            "McpBridge.server_unavailable_with_hint",
            default="MCP server {label} is not available: {hint} ({detail})",
            label=label,
            hint=hint,
            detail=detail,
        )
    return _tr(
        "McpBridge.server_unavailable",
        default="MCP server {label} is not available: {detail}",
        label=label,
        detail=detail,
    )


def _list_server_tools(server: dict, cancel_event=None) -> list[dict]:
    allowed = _pet_mcp.tool_scope(server.get("allowed_tools", []))
    if allowed is None:
        return []
    if server.get("transport") == "http":
        tools = _list_http_tools(server, cancel_event)
    else:
        tools = _stdio_client(server).list_tools(cancel_event)
    if allowed:
        allowed_set = set(allowed)
        tools = [tool for tool in tools if str(tool.get("name", "")) in allowed_set]
    return tools


def _server_args(server: dict) -> list[str]:
    args = server.get("args", []) or []
    if isinstance(args, str):
        return [part for part in args.split(" ") if part]
    if isinstance(args, list):
        return [str(arg) for arg in args if str(arg)]
    return []


def _resolve_command(command: str) -> str:
    command = str(command or "").strip()
    if not command:
        return command
    has_path_part = any(sep in command for sep in ("/", "\\"))
    if has_path_part or os.path.isabs(command):
        if os.path.exists(command):
            return command
        if os.name == "nt" and not os.path.splitext(command)[1]:
            for suffix in (".cmd", ".exe", ".bat"):
                candidate = command + suffix
                if os.path.exists(candidate):
                    return candidate
        return command
    found = shutil.which(command)
    if found:
        return found
    if os.name == "nt":
        for suffix in (".cmd", ".exe", ".bat"):
            found = shutil.which(command + suffix)
            if found:
                return found
    return command


def _validated_stdio_command(server: dict) -> tuple[str, list[str], str]:
    command = str(server.get("command", "") or "").strip()
    if not command:
        raise ValueError(_tr("McpBridge.stdio_command_empty", default="stdio MCP command is empty"))
    args = _server_args(server)
    cwd = Path(str(server.get("cwd", "") or _APP_DIR)).expanduser().resolve()
    if not cwd.is_dir():
        raise NotADirectoryError(str(cwd))
    if args:
        name = _pet_mcp.bundled_server(command, args[0], cwd, _APP_DIR)
        if name:
            return str(_cli_program(name)), args[1:], str(cwd)
    return _resolve_command(command), args, str(cwd)


def _mcp_result_text(result) -> str:
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)
    if result.get("isError"):
        prefix = "MCP tool returned an error: "
    else:
        prefix = ""
    parts = []
    for item in result.get("content", []) or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        elif item.get("type") == "image":
            parts.append("[MCP image output omitted]")
        elif item:
            parts.append(json.dumps(item, ensure_ascii=False))
    if result.get("structuredContent") is not None:
        parts.append(json.dumps(result.get("structuredContent"), ensure_ascii=False))
    return prefix + ("\n".join(part for part in parts if part).strip() or json.dumps(result, ensure_ascii=False))


class McpCancelEvent(threading.Event):
    """Wake native waits immediately while remaining an Event for other tools."""

    def __init__(self):
        super().__init__()
        self.native = _pet_mcp.Cancel()

    def set(self):
        super().set()
        self.native.cancel()

    def clear(self):
        self.native = _pet_mcp.Cancel()
        super().clear()


def _options(server: dict) -> dict:
    options = {"timeout_seconds": _server_timeout_seconds(server), "label": str(server.get("label", ""))}
    if "max_concurrency" in server:
        options["max_concurrency"] = max(1, min(128, int(server["max_concurrency"])))
    return options


def _request(handle, method: str, params: dict, cancel_event=None):
    token = cancel_event.native if isinstance(cancel_event, McpCancelEvent) else cancel_event
    try:
        return handle.request(method, params, token)
    except TimeoutError as exc:
        raise TimeoutError(_tr(
            "McpBridge.request_timeout", default="MCP request timed out: {method}", method=method,
        )) from exc


class StdioMcpClient:
    """A private context owns its process. Discovery and dispatch borrow pooled clients."""

    def __init__(self, server: dict, *, _shared: bool = False):
        command, args, cwd = _validated_stdio_command(server)
        env = server.get("env")
        self._handle = _pet_mcp.Handle({
            **_options(server), "transport": "stdio", "command": command, "args": args, "cwd": cwd,
            "env": {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {},
        }, _shared)
        # Defer pooled initialization until the caller supplies its cancellation token.
        if not _shared:
            _request(self._handle, "initialize", {})

    @property
    def alive(self) -> bool:
        return self._handle.alive

    def list_tools(self, cancel_event=None) -> list[dict]:
        return _request(self._handle, "tools/list", {}, cancel_event)["tools"]

    def call_tool(self, name: str, arguments: dict, cancel_event=None) -> str:
        return _mcp_result_text(_request(
            self._handle, "tools/call", {"name": name, "arguments": arguments}, cancel_event,
        ))

    def close(self):
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self.close()


def _stdio_client(server: dict) -> StdioMcpClient:
    return StdioMcpClient(server, _shared=True)


def _http_client(server: dict):
    url = str(server.get("url", "") or "").strip()
    if not url:
        raise ValueError(_tr("McpBridge.http_url_empty", default="HTTP MCP server url is empty"))
    return _pet_mcp.Handle({
        **_options(server), "transport": "http", "url": url,
        "authorization": str(server.get("authorization", "") or "").strip(),
        "headers": server.get("headers") or {},
    }, True)


def _list_http_tools(server: dict, cancel_event=None) -> list[dict]:
    return _request(_http_client(server), "tools/list", {}, cancel_event)["tools"]


def _call_http_tool(server: dict, name: str, arguments: dict, cancel_event=None) -> str:
    return _mcp_result_text(_request(
        _http_client(server), "tools/call", {"name": name, "arguments": arguments}, cancel_event,
    ))


def close_mcp_clients():
    _pet_mcp.close_all()


def _extract_stdio_message(buffer: bytes) -> tuple[dict | None, bytes]:
    return _pet_mcp.extract_stdio(buffer)


def _parse_http_response(raw: str, expected_id=None) -> dict:
    return _pet_mcp.parse_http(raw, expected_id)


atexit.register(close_mcp_clients)
