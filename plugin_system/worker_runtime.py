from __future__ import annotations

import builtins
import importlib.util
import os
import sys
import traceback
import types
from pathlib import Path
from typing import Any

from .models import PluginError, PluginManifest
from .sdk import PluginContext, _json_value, managed_context_view


SAFE_IMPORT_ROOTS = frozenset({
    "abc", "array", "base64", "binascii", "bisect", "calendar", "collections",
    "contextlib", "copy", "csv", "dataclasses", "datetime", "decimal", "enum",
    "functools", "fractions", "hashlib", "heapq", "hmac", "html", "itertools",
    "json", "math", "numbers", "operator", "random", "re", "statistics", "string",
    "struct", "textwrap", "time", "typing", "unicodedata", "uuid",
})


class ManagedPluginRuntime:
    def __init__(
        self,
        root: Path,
        manifest: PluginManifest,
        transport,
        *,
        install_audit_hook: bool = True,
    ):
        self.root = Path(root).resolve()
        self.manifest = manifest
        self.transport = transport
        self.context = PluginContext(manifest.id, transport)
        self.module = None
        self.deactivate_callback = None
        self._original_import = builtins.__import__
        self._audit_hook_enabled = bool(install_audit_hook)
        self._python_paths = [self.root, self.root / "vendor"]
        self._managed_module_names: set[str] = set()

    def activate(self) -> None:
        if self.manifest.language == "python":
            self._activate_python()
        else:
            raise PluginError(f"Unsupported language in the Python worker: {self.manifest.language}")

    def deactivate(self, reason: str = "disabled") -> None:
        callback = self.deactivate_callback
        self.deactivate_callback = None
        if callable(callback):
            try:
                callback(reason)
            except Exception:
                self.context.log.error(traceback.format_exc())
        self.context.close()

    def invoke_callback(self, callback_id: str, payload: Any) -> Any:
        callback = self.context._callbacks.get(str(callback_id))
        if callback is None:
            raise KeyError(f"Unknown plugin callback: {callback_id}")
        return _json_value(callback(payload))

    def _plugin_local_import_exists(self, root_name: str) -> bool:
        relative = Path(*root_name.split("."))
        for base in self._python_paths:
            if (base / relative).with_suffix(".py").is_file():
                return True
            if (base / relative / "__init__.py").is_file():
                return True
        return False

    def _safe_import(self, name, globals=None, locals=None, fromlist=(), level=0):
        requested_name = str(name or "")
        root_name = requested_name.split(".", 1)[0]
        if level:
            package = str((globals or {}).get("__package__", "") or "")
            if not package:
                raise ImportError("Relative imports require a plugin package")
            requested_name = importlib.util.resolve_name("." * level + requested_name, package)
            root_name = requested_name.split(".", 1)[0]
        if root_name in SAFE_IMPORT_ROOTS:
            return self._original_import(name, globals, locals, fromlist, level)
        if not self._plugin_local_import_exists(root_name):
            raise ImportError(
                f"Managed plugin import is blocked: {name}. Use the capability API or native mode."
            )
        module = self._load_managed_module(requested_name)
        if fromlist:
            for child in fromlist:
                child_name = str(child or "")
                if not child_name or child_name == "*" or hasattr(module, child_name):
                    continue
                full_name = f"{requested_name}.{child_name}"
                if self._plugin_local_import_exists(full_name):
                    setattr(module, child_name, self._load_managed_module(full_name))
            return module
        return sys.modules.get(root_name, module)

    def _managed_module_source(self, full_name: str) -> tuple[Path, bool] | None:
        relative = Path(*full_name.split("."))
        for base in self._python_paths:
            source = (base / relative).with_suffix(".py")
            if source.is_file():
                return source.resolve(), False
            package = base / relative / "__init__.py"
            if package.is_file():
                return package.resolve(), True
        return None

    def _load_managed_module(self, full_name: str):
        existing = sys.modules.get(full_name)
        if existing is not None:
            module_file = getattr(existing, "__file__", "")
            try:
                if module_file and any(Path(module_file).resolve().is_relative_to(path) for path in self._python_paths):
                    return existing
            except OSError:
                pass
            if full_name in self._managed_module_names:
                return existing
            raise ImportError(f"Managed plugin module collides with a host module: {full_name}")

        parts = full_name.split(".")
        if len(parts) > 1:
            parent_name = ".".join(parts[:-1])
            parent = self._load_managed_module(parent_name)
        else:
            parent_name = ""
            parent = None
        resolved = self._managed_module_source(full_name)
        if resolved is None:
            raise ImportError(f"Managed plugin source module was not found: {full_name}")
        source_path, is_package = resolved
        source = source_path.read_text(encoding="utf-8-sig")
        module = types.ModuleType(full_name)
        module.__file__ = str(source_path)
        module.__package__ = full_name if is_package else parent_name
        if is_package:
            module.__path__ = [str(source_path.parent)]
        module.__dict__["__builtins__"] = self._safe_builtins()
        sys.modules[full_name] = module
        self._managed_module_names.add(full_name)
        if parent is not None:
            setattr(parent, parts[-1], module)
        try:
            code = compile(source, str(source_path), "exec", dont_inherit=True)
            exec(code, module.__dict__, module.__dict__)
        except BaseException:
            sys.modules.pop(full_name, None)
            self._managed_module_names.discard(full_name)
            if parent is not None and getattr(parent, parts[-1], None) is module:
                delattr(parent, parts[-1])
            raise
        return module

    def _safe_builtins(self) -> dict[str, Any]:
        names = {
            "__build_class__", "abs", "all", "any", "ascii", "bin", "bool", "bytearray",
            "bytes", "callable", "chr", "classmethod", "complex", "dict", "dir", "divmod",
            "enumerate", "BaseException", "Exception", "AttributeError", "ImportError",
            "NameError", "StopIteration", "ModuleNotFoundError", "filter", "float", "format", "frozenset", "getattr",
            "hasattr", "hash", "hex", "IndexError", "int", "isinstance", "issubclass", "iter",
            "KeyError", "len", "list", "map", "max", "MemoryError", "min", "next", "object",
            "oct", "ord", "OverflowError", "pow", "print", "property", "range", "repr", "reversed",
            "round", "RuntimeError", "set", "setattr", "slice", "sorted", "staticmethod", "str",
            "sum", "super", "tuple", "TypeError", "ValueError", "zip", "ZeroDivisionError",
        }
        result = {name: getattr(builtins, name) for name in names}
        result["__import__"] = self._safe_import
        return result

    def _install_python_audit_hook(self) -> None:
        allowed_roots = [path.resolve() for path in self._python_paths if path.exists()]
        try:
            allowed_roots.append(Path(sys.base_prefix).resolve())
        except OSError:
            pass

        def audit(event, args):
            if event in {
                "subprocess.Popen", "os.system", "os.posix_spawn", "socket.__new__",
                "ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function",
            }:
                raise PermissionError(
                    f"Managed plugin operation is blocked by the capability boundary: {event}"
                )
            if event == "open" and args:
                raw_path = args[0]
                mode = str(args[1] if len(args) > 1 else "r")
                if isinstance(raw_path, int):
                    return
                try:
                    path = Path(os.fspath(raw_path)).resolve()
                except (TypeError, ValueError, OSError):
                    raise PermissionError("Managed plugin attempted to open an invalid path")
                if any(flag in mode for flag in ("w", "a", "+", "x")):
                    raise PermissionError("Managed plugins must write files through ctx.filesystem")
                if not any(path.is_relative_to(root) for root in allowed_roots):
                    raise PermissionError("Managed plugins must read files through ctx.filesystem")

        sys.addaudithook(audit)

    def _activate_python(self) -> None:
        entry = (self.root / self.manifest.entrypoints["worker"]).resolve()
        if not entry.is_relative_to(self.root) or not entry.is_file():
            raise PluginError("Managed Python entrypoint is outside the plugin root")
        source = entry.read_text(encoding="utf-8-sig")
        if self._audit_hook_enabled:
            self._install_python_audit_hook()
        module_name = f"bandoripet_plugin_{self.manifest.id.replace('.', '_').replace('-', '_')}"
        module = types.ModuleType(module_name)
        module.__file__ = str(entry)
        module.__package__ = ""
        module.__dict__["__builtins__"] = self._safe_builtins()
        sys.modules[module_name] = module
        code = compile(source, str(entry), "exec", dont_inherit=True)
        exec(code, module.__dict__, module.__dict__)
        activate = getattr(module, "activate", None)
        if not callable(activate):
            raise PluginError("Managed Python entrypoint must define activate(ctx)")
        self.module = module
        self.deactivate_callback = getattr(module, "deactivate", None)
        activate(managed_context_view(self.context))
