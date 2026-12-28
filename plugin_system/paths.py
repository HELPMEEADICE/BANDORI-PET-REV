from __future__ import annotations

import copy
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_data_path

from bandori_core import _pet_plugin as native
from bandori_core.app_info import APP_NAME

from .models import PluginError

STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class PluginPaths:
    root: Path
    packages: Path
    data: Path
    staging: Path
    logs: Path
    state_file: Path

    def ensure(self) -> "PluginPaths":
        for path in (self.root, self.packages, self.data, self.staging, self.logs):
            path.mkdir(parents=True, exist_ok=True)
        return self


def plugin_paths(root: str | Path | None = None, *, create: bool = True) -> PluginPaths:
    if root is None:
        override = os.environ.get("BANDORI_PET_PLUGIN_HOME", "").strip()
        root_path = Path(override).expanduser() if override else user_data_path(APP_NAME, APP_NAME) / "plugins"
    else:
        root_path = Path(root)
    root_path = root_path.resolve()
    result = PluginPaths(
        root=root_path,
        packages=root_path / "packages",
        data=root_path / "data",
        staging=root_path / "staging",
        logs=root_path / "logs",
        state_file=root_path / "plugins.json",
    )
    return result.ensure() if create else result


class PluginStateStore:
    """Atomic state storage. The main process is the only writer."""

    def __init__(self, paths: PluginPaths | None = None):
        self.paths = paths or plugin_paths()
        self._lock = threading.RLock()

    def load(self) -> dict[str, Any]:
        return native.load_state(self.paths.state_file)

    def save(self, state: dict[str, Any]) -> None:
        with self._lock:
            native.save_state(self.paths.state_file, state)

    def mutate(self, callback):
        with self._lock:
            before, state = native.snapshot(self.paths.state_file)
            result = callback(state)
            native.save_state(self.paths.state_file, state, before)
            return result

    def plugin(self, plugin_id: str) -> dict[str, Any]:
        return native.load_state(self.paths.state_file, str(plugin_id))

    def set_plugin(self, plugin_id: str, value: dict[str, Any]) -> None:
        def update(state):
            state["plugins"][plugin_id] = copy.deepcopy(value)
        self.mutate(update)

    def trusted_fingerprints(self) -> set[str]:
        return set(self.load().get("trusted_publishers", {}))

    def trust_publisher(self, fingerprint: str, publisher: str = "") -> None:
        fingerprint = str(fingerprint or "").lower().strip()
        if not fingerprint:
            raise PluginError("Publisher fingerprint is required")
        def update(state):
            state["trusted_publishers"][fingerprint] = {
                "publisher": str(publisher or "").strip(),
            }
        self.mutate(update)
