from __future__ import annotations

import ast
import json
import platform
from pathlib import Path

from bandori_core import _pet_plugin as native
from bandori_core.app_info import APP_VERSION

from .models import (
    PluginError,
    PluginManifest,
    ScanReport,
    SecurityFinding,
    SignatureInfo,
    current_platform_name,
)
from .wasm_worker import validate_entrypoint

SCANNER_VERSION = "1.1.0"


def _syntax_facts(tree: ast.AST):
    # Preserve NodeVisitor's preorder without consuming Python recursion depth.
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield ("import", alias.name, node.lineno, None)
        elif isinstance(node, ast.ImportFrom):
            yield ("from", node.module or "", node.lineno, None)
        elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            arg = node.args[1] if len(node.args) > 1 else None
            attr = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None
            yield ("call", name, node.lineno, attr)
        elif isinstance(node, ast.Attribute):
            yield ("attr", node.attr, node.lineno, None)
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _scan_python(relative: str, text: str, managed: bool) -> list[dict]:
    try:
        tree = ast.parse(text, filename=relative)
    except SyntaxError as exc:
        return [SecurityFinding(
            rule="PY_SYNTAX_ERROR",
            severity="high",
            message=f"Python source cannot be parsed: {exc.msg}",
            path=relative,
            line=int(exc.lineno or 0),
            blocking=True,
        ).to_dict()]
    return native.python_findings(relative, managed, list(_syntax_facts(tree)))


def inspect_python_sources(root: Path, request: Path, reply: Path) -> None:
    """Inspect the Rust installer's private staging tree without importing it."""
    root = root.resolve(strict=True)
    if request.resolve(strict=True).parent != root.parent or reply.resolve().parent != root.parent:
        raise ValueError("Invalid plugin inspection paths")
    options = json.loads(request.read_text(encoding="utf-8"))
    results = []
    for relative in options["sources"]:
        path = (root / relative).resolve(strict=True)
        if not path.is_relative_to(root) or path.suffix.lower() != ".py" or path.stat().st_size > 16 << 20:
            raise ValueError("Invalid plugin inspection input")
        results.extend(_scan_python(relative, path.read_text(encoding="utf-8-sig"), options["managed"]))
        if len(results) > 20_000:
            raise ValueError("Too many Python security findings")
    with reply.open("x", encoding="utf-8") as stream:
        json.dump(results, stream, ensure_ascii=False)


def scan_plugins(root: Path) -> list[dict]:
    """Discover candidates. Full authorisation still requires staging and language checks."""
    return native.discover(root, APP_VERSION, current_platform_name(), platform.machine())


def scan_plugin_directory(
    root: Path,
    manifest: PluginManifest,
    *,
    package_sha256: str,
    signature: SignatureInfo | None = None,
) -> ScanReport:
    root = Path(root).resolve()
    findings: list[SecurityFinding] = []
    managed = manifest.execution == "managed"
    signature = signature or SignatureInfo()
    fields = manifest.to_dict()
    inspection = native.scan(root, fields, signature.valid)
    for relative in inspection["sources"]:
        path = root / relative
        suffix = path.suffix.lower()
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(SecurityFinding(
                rule="UNREADABLE_SOURCE",
                severity="high",
                message=f"Source file is not readable UTF-8 text: {exc}",
                path=relative,
                blocking=managed,
            ))
            continue
        if suffix == ".py":
            inspection["findings"].extend(_scan_python(relative, text, managed))
        else:
            try:
                validate_entrypoint(root, relative, language="lua")
            except PluginError as exc:
                findings.append(SecurityFinding(
                    rule="LUA_SYNTAX_ERROR", severity="high", message=str(exc),
                    path=relative, blocking=True,
                ))
    for entrypoint in inspection["wasm"]:
        try:
            validate_entrypoint(root, entrypoint)
        except PluginError as exc:
            findings.append(SecurityFinding(
                rule="INVALID_WASM", severity="critical", message=str(exc),
                path=entrypoint, blocking=True,
                recommendation="Check the Rust worker installation, module imports and plugin ABI.",
            ))
    inspection["findings"].extend(item.to_dict() for item in findings)
    return ScanReport.from_dict(native.report(
        fields, inspection["findings"], signature.to_dict(), package_sha256,
    ))


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    return native.sha256_file(path)


def sha256_directory(root: Path) -> str:
    return native.sha256_directory(root)
