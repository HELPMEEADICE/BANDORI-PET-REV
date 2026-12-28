from __future__ import annotations

import copy
import platform
import shutil
import tempfile
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from bandori_core import _pet_plugin as native
from bandori_core.app_info import APP_VERSION
from bandori_services.public_network import open_public_url

from .models import (
    InstallPreview,
    PluginError,
    PluginManifest,
    SignatureInfo,
    current_platform_name,
)
from .paths import PluginPaths, PluginStateStore, plugin_paths
from .scanner import scan_plugin_directory

MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MAX_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 256 * 1024 * 1024
MAX_PACKAGE_FILES = 20_000
MAX_UPDATE_DESCRIPTOR_BYTES = 256 * 1024


class PluginInstaller:
    def __init__(
        self,
        paths: PluginPaths | None = None,
        state_store: PluginStateStore | None = None,
    ) -> None:
        self.paths = paths or plugin_paths()
        self.state = state_store or PluginStateStore(self.paths)
        self._previews: dict[str, InstallPreview] = {}
        self._seals: dict[str, str] = {}
        self._backend = native.Installer(
            self.state.paths.state_file, self.paths.packages, self.paths.staging, self.paths.data
        )

    def _new_stage(self) -> Path:
        self.paths.ensure()
        return Path(tempfile.mkdtemp(prefix="install-", dir=str(self.paths.staging)))

    def stage_local(self, source: str | Path) -> InstallPreview:
        path = Path(source).expanduser().resolve()
        return self._stage(path, str(path))

    def _stage(self, path: Path, source: str, expected: str = "") -> InstallPreview:
        stage = self._new_stage()
        payload = stage / "payload"
        try:
            result = native.stage(path, payload, list(self.state.trusted_fingerprints()),
                                  APP_VERSION, current_platform_name(), platform.machine())
            if expected and result["package_sha256"] != expected.lower().strip():
                raise PluginError("Downloaded plugin SHA-256 does not match the update descriptor")
            manifest = PluginManifest._normalized(result["manifest"])
            report = scan_plugin_directory(
                payload, manifest, package_sha256=result["package_sha256"],
                signature=SignatureInfo.from_dict(result["signature"]),
            )
            token = uuid.uuid4().hex
            preview = InstallPreview(
                token=token, staging_path=str(stage), source=source, manifest=manifest,
                report=report, requires_insecure_transport_confirmation=source.lower().startswith("http://"),
                permission_changes=native.permission_changes(
                    self.state.plugin(manifest.id).get("permissions", {}), manifest.permissions,
                ),
            )
            self._previews[token] = copy.deepcopy(preview)
            self._seals[token] = result["payload_sha256"]
            return preview
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    def stage_url(
        self,
        url: str,
        *,
        allow_insecure_http: bool = False,
        expected_sha256: str = "",
    ) -> InstallPreview:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        if parsed.scheme.lower() not in {"http", "https"}:
            raise PluginError("Remote plugin URLs must use HTTP or HTTPS")
        if parsed.scheme.lower() == "http" and not allow_insecure_http:
            raise PluginError("HTTP plugin downloads require explicit insecure transport confirmation")
        download_stage = self._new_stage()
        package_path = download_stage / "download.bdplugin"
        try:
            with open_public_url(
                url,
                timeout=20,
                max_redirects=5,
                headers={
                    "Accept": "application/zip, application/octet-stream;q=0.9",
                    "Accept-Encoding": "identity",
                },
            )[0] as response:
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > MAX_PACKAGE_BYTES:
                            raise PluginError("Remote plugin exceeds the 256 MiB download limit")
                    except ValueError:
                        pass
                written = 0
                with package_path.open("wb") as output:
                    while True:
                        chunk = response.read(min(1024 * 1024, MAX_PACKAGE_BYTES + 1 - written))
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_PACKAGE_BYTES:
                            raise PluginError("Remote plugin exceeds the 256 MiB download limit")
                        output.write(chunk)
            return self._stage(package_path, str(url), expected_sha256)
        finally:
            shutil.rmtree(download_stage, ignore_errors=True)

    def commit(
        self,
        preview_or_token: InstallPreview | str,
        *,
        enable: bool | None = None,
        trust_publisher: bool = False,
        allow_downgrade: bool = False,
    ) -> dict[str, Any]:
        token = preview_or_token.token if isinstance(preview_or_token, InstallPreview) else str(preview_or_token)
        preview = self._previews.get(token)
        if preview is None:
            raise PluginError("Install preview expired or does not belong to this installer")
        installed = self._backend.commit(
            preview.to_dict(include_staging_path=True), self._seals[token],
            enable, trust_publisher, allow_downgrade,
        )
        self.cancel(token)
        return installed

    def cancel(self, preview_or_token: InstallPreview | str) -> None:
        token = preview_or_token.token if isinstance(preview_or_token, InstallPreview) else str(preview_or_token)
        self._seals.pop(token, None)
        preview = self._previews.pop(token, None)
        if preview is not None:
            shutil.rmtree(preview.staging_path, ignore_errors=True)

    def list_installed(self) -> list[dict[str, Any]]:
        return self._backend.list_installed()

    def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        return self._backend.set_enabled(plugin_id, bool(enabled))

    def set_permissions(self, plugin_id: str, permissions: dict[str, Any]) -> dict[str, Any]:
        return self._backend.set_permissions(plugin_id, permissions)

    def rollback(self, plugin_id: str) -> dict[str, Any]:
        return self._backend.rollback(plugin_id)

    def uninstall(self, plugin_id: str, *, delete_data: bool = False) -> None:
        self._backend.uninstall(plugin_id, delete_data)

    def check_update(self, plugin_id: str) -> dict[str, Any]:
        item = self.state.plugin(plugin_id)
        active_version = str(item.get("active_version", "") or "")
        active = item.get("versions", {}).get(active_version, {})
        manifest = active.get("manifest", {}) if isinstance(active, dict) else {}
        update_url = str(manifest.get("update_url", "") or "").strip()
        if not update_url:
            raise PluginError("Plugin does not declare an update URL")
        parsed = urllib.parse.urlsplit(update_url)
        if parsed.scheme.lower() != "https":
            raise PluginError("Update descriptors must use HTTPS")
        response, _final_url = open_public_url(
            update_url,
            timeout=15,
            max_redirects=5,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        with response:
            payload = response.read(MAX_UPDATE_DESCRIPTOR_BYTES + 1)
        return native.update_descriptor(payload, plugin_id, active_version)
