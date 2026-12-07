"""Python interface to the lightweight VRM inspection in pet-assets."""

from pathlib import Path

from bandori_models.native_assets import request


def read_vrm_manifest(path: Path) -> dict:
    return request("vrm", path=str(path), metadata="manifest")


def read_vrm_settings(path: Path) -> dict:
    return request("vrm", path=str(path), metadata="settings")


def vrm_capabilities(path: Path) -> dict:
    return request("vrm", path=str(path), metadata="capabilities")
