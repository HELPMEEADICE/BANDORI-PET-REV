from __future__ import annotations

import ast
import platform
import re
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
class _PythonVisitor(ast.NodeVisitor):
    IMPORT_RULES = {
        "ctypes": ("PY_NATIVE_MEMORY", "critical", "system.native"),
        "cffi": ("PY_NATIVE_MEMORY", "critical", "system.native"),
        "subprocess": ("PY_PROCESS", "high", "system.process"),
        "multiprocessing": ("PY_PROCESS", "high", "system.process"),
        "socket": ("PY_NETWORK", "high", "network"),
        "http": ("PY_NETWORK", "high", "network"),
        "urllib": ("PY_NETWORK", "high", "network"),
        "requests": ("PY_NETWORK", "high", "network"),
        "os": ("PY_OS_ACCESS", "high", "system"),
        "pathlib": ("PY_FILESYSTEM", "high", "filesystem"),
        "shutil": ("PY_FILESYSTEM", "high", "filesystem"),
        "tempfile": ("PY_FILESYSTEM", "high", "filesystem"),
        "importlib": ("PY_DYNAMIC_IMPORT", "high", "system.dynamic_code"),
        "marshal": ("PY_OPAQUE_CODE", "critical", "system.dynamic_code"),
        "pickle": ("PY_DESERIALIZATION", "high", "filesystem.read"),
    }
    CALL_RULES = {
        "eval": ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
        "exec": ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
        "compile": ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
        "__import__": ("PY_DYNAMIC_IMPORT", "critical", "system.dynamic_code"),
        "open": ("PY_DIRECT_FILE", "high", "filesystem"),
        "breakpoint": ("PY_DEBUGGER", "high", "system.debug"),
    }

    def __init__(self, path: str, managed: bool):
        self.path = path
        self.managed = managed
        self.findings: list[SecurityFinding] = []

    def _add(self, node, rule: str, severity: str, permission: str, evidence: str):
        self.findings.append(SecurityFinding(
            rule=rule,
            severity=severity,
            message=f"Code directly uses {permission}; use the plugin capability API instead",
            path=self.path,
            line=int(getattr(node, "lineno", 0) or 0),
            evidence=evidence[:240],
            blocking=self.managed and severity in {"high", "critical"},
            inferred_permission=permission,
        ))

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            root = alias.name.split(".", 1)[0]
            if root in self.IMPORT_RULES:
                rule, severity, permission = self.IMPORT_RULES[root]
                self._add(node, rule, severity, permission, f"import {alias.name}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        root = str(node.module or "").split(".", 1)[0]
        if root in self.IMPORT_RULES:
            rule, severity, permission = self.IMPORT_RULES[root]
            self._add(node, rule, severity, permission, f"from {node.module} import ...")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        name = ""
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        if name in self.CALL_RULES:
            rule, severity, permission = self.CALL_RULES[name]
            self._add(node, rule, severity, permission, f"{name}(...)")
        elif name in {"getattr", "setattr", "delattr"}:
            attribute = node.args[1] if len(node.args) > 1 else None
            if not isinstance(attribute, ast.Constant) or not isinstance(attribute.value, str):
                self._add(
                    node,
                    "PY_DYNAMIC_REFLECTION",
                    "high",
                    "system.dynamic_code",
                    f"{name}(..., dynamic_name)",
                )
            elif attribute.value.startswith("_"):
                self._add(
                    node,
                    "PY_PRIVATE_REFLECTION",
                    "critical",
                    "system.dynamic_code",
                    f"{name}(..., {attribute.value!r})",
                )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        if node.attr.startswith("__") and node.attr.endswith("__"):
            self._add(
                node,
                "PY_DUNDER_REFLECTION",
                "high",
                "system.dynamic_code",
                node.attr,
            )
        self.generic_visit(node)


def _scan_lua(path: str, text: str, managed: bool) -> list[SecurityFinding]:
    findings: list[SecurityFinding] = []
    try:
        from lupa.luajit21 import LuaRuntime

        parser = LuaRuntime(
            register_eval=False,
            register_builtins=False,
            max_memory=8 * 1024 * 1024,
        )
        parser.compile(text)
    except ImportError:
        findings.append(SecurityFinding(
            rule="LUA_SCANNER_UNAVAILABLE",
            severity="high",
            message="Lua syntax validation is unavailable",
            path=path,
            blocking=managed,
        ))
    except Exception as exc:
        match = re.search(r":(\d+):", str(exc))
        findings.append(SecurityFinding(
            rule="LUA_SYNTAX_ERROR",
            severity="high",
            message=f"Lua source cannot be parsed: {exc}",
            path=path,
            line=int(match.group(1)) if match else 0,
            blocking=True,
        ))
    return findings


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
            try:
                tree = ast.parse(text, filename=relative)
            except SyntaxError as exc:
                findings.append(SecurityFinding(
                    rule="PY_SYNTAX_ERROR",
                    severity="high",
                    message=f"Python source cannot be parsed: {exc.msg}",
                    path=relative,
                    line=int(exc.lineno or 0),
                    blocking=True,
                ))
                continue
            visitor = _PythonVisitor(relative, managed)
            visitor.visit(tree)
            findings.extend(visitor.findings)
        else:
            findings.extend(_scan_lua(relative, text, managed))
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
