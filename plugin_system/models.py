from __future__ import annotations

import re
import sys
import platform
from dataclasses import asdict, dataclass, field
from typing import Any


from bandori_core.app_info import APP_VERSION


PLUGIN_SCHEMA_VERSION = 1
PLUGIN_API_VERSION = "1.0"
PLUGIN_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{1,126}[a-z0-9])?$")
PROCESS_TARGETS = frozenset({"main", "pet", "chat", "settings", "radial"})
ENTRYPOINT_SUFFIXES = {"python": ".py", "lua": ".lua", "wasm": ".wasm"}
SUPPORTED_LANGUAGES = frozenset(ENTRYPOINT_SUFFIXES)
SUPPORTED_EXECUTIONS = frozenset({"managed", "native"})
PLATFORM_NAMES = {
    "win32": "windows",
    "darwin": "macos",
}
RISK_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


from bandori_core import _pet_plugin as native
from bandori_core._pet_plugin import PluginError as PluginError


def current_platform_name() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    return PLATFORM_NAMES.get(sys.platform, sys.platform)


@dataclass(frozen=True)
class PluginManifest:
    schema_version: int
    id: str
    name: str
    version: str
    api: str
    app: str
    language: str
    execution: str
    entrypoints: dict[str, str]
    permissions: dict[str, Any] = field(default_factory=dict)
    platforms: tuple[str, ...] = ()
    architectures: tuple[str, ...] = ()
    update_url: str = ""
    description: str = ""
    author: str = ""
    homepage: str = ""

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        *,
        check_compatibility: bool = True,
    ) -> "PluginManifest":
        return cls._normalized(native.manifest(
            raw, APP_VERSION if check_compatibility else "", current_platform_name(), platform.machine()
        ))

    @classmethod
    def from_bytes(cls, payload: bytes, *, check_compatibility: bool = True) -> "PluginManifest":
        return cls._normalized(native.manifest(
            payload, APP_VERSION if check_compatibility else "", current_platform_name(), platform.machine()
        ))

    @classmethod
    def _normalized(cls, fields: dict[str, Any]) -> "PluginManifest":
        return cls(**{**fields, "platforms": tuple(fields["platforms"]),
                      "architectures": tuple(fields["architectures"])})

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["platforms"] = list(self.platforms)
        data["architectures"] = list(self.architectures)
        return data


@dataclass(frozen=True)
class SecurityFinding:
    rule: str
    severity: str
    message: str
    path: str = ""
    line: int = 0
    evidence: str = ""
    blocking: bool = False
    inferred_permission: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SecurityFinding":
        if not isinstance(raw, dict):
            raw = {}
        return cls(
            rule=str(raw.get("rule", "") or ""),
            severity=str(raw.get("severity", "info") or "info"),
            message=str(raw.get("message", "") or ""),
            path=str(raw.get("path", "") or ""),
            line=max(0, int(raw.get("line", 0) or 0)),
            evidence=str(raw.get("evidence", "") or ""),
            blocking=bool(raw.get("blocking", False)),
            inferred_permission=str(raw.get("inferred_permission", "") or ""),
            recommendation=str(raw.get("recommendation", "") or ""),
        )


@dataclass(frozen=True)
class SignatureInfo:
    status: str = "unsigned"
    fingerprint: str = ""
    publisher: str = ""
    message: str = "Plugin package is unsigned"
    trusted: bool = False

    @property
    def valid(self) -> bool:
        return self.status in {"valid", "valid_untrusted", "valid_trusted"}

    @property
    def invalid(self) -> bool:
        return self.status in {"invalid", "unavailable"}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SignatureInfo":
        if not isinstance(raw, dict):
            raw = {}
        return cls(
            status=str(raw.get("status", "unsigned") or "unsigned"),
            fingerprint=str(raw.get("fingerprint", "") or ""),
            publisher=str(raw.get("publisher", "") or ""),
            message=str(raw.get("message", "Plugin package is unsigned") or ""),
            trusted=bool(raw.get("trusted", False)),
        )


@dataclass
class ScanReport:
    scanner_version: str
    package_sha256: str
    risk: str
    findings: list[SecurityFinding]
    inferred_permissions: list[str]
    declared_permissions: dict[str, Any]
    signature: SignatureInfo = field(default_factory=SignatureInfo)

    @property
    def blocked(self) -> bool:
        return self.signature.invalid or any(item.blocking for item in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanner_version": self.scanner_version,
            "package_sha256": self.package_sha256,
            "risk": self.risk,
            "blocked": self.blocked,
            "findings": [item.to_dict() for item in self.findings],
            "inferred_permissions": list(self.inferred_permissions),
            "declared_permissions": self.declared_permissions,
            "signature": self.signature.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScanReport":
        return cls(
            scanner_version=str(raw.get("scanner_version", "")),
            package_sha256=str(raw.get("package_sha256", "")),
            risk=str(raw.get("risk", "info")),
            findings=[SecurityFinding.from_dict(item) for item in raw.get("findings", []) if isinstance(item, dict)],
            inferred_permissions=[str(item) for item in raw.get("inferred_permissions", [])],
            declared_permissions=raw.get("declared_permissions", {}) if isinstance(raw.get("declared_permissions"), dict) else {},
            signature=SignatureInfo.from_dict(raw.get("signature", {})),
        )


@dataclass
class InstallPreview:
    token: str
    staging_path: str
    source: str
    manifest: PluginManifest
    report: ScanReport
    requires_insecure_transport_confirmation: bool = False
    permission_changes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_staging_path: bool = False) -> dict[str, Any]:
        result = {
            "token": self.token,
            "source": self.source,
            "manifest": self.manifest.to_dict(),
            "report": self.report.to_dict(),
            "requires_insecure_transport_confirmation": self.requires_insecure_transport_confirmation,
            "permission_changes": self.permission_changes,
        }
        if include_staging_path:
            result["staging_path"] = self.staging_path
        return result


def highest_risk(findings: list[SecurityFinding]) -> str:
    return max(
        (item.severity for item in findings),
        key=lambda value: RISK_ORDER.get(value, 0),
        default="info",
    )
