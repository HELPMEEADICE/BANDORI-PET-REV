"""Exercise native chat DLL discovery without initializing PortAudio or any device."""
import site
import platform
import struct
import sys
import sysconfig
from pathlib import Path

import pytest
from PySide6.QtCore import QProcessEnvironment

from bandori_audio.chat_libraries import configure_chat_audio, validate_bundled_audio
from bandori_core import native_chat
from tests.native_runtime import running


SNDFILE = "BANDORI_CHAT_SNDFILE_DLL"
PORTAUDIO = "BANDORI_CHAT_PORTAUDIO_DLL"


def _wheel_files(root, arm=False):
    sndfile = root / "_soundfile_data" / ("libsndfile_arm64.dll" if arm else "libsndfile_x64.dll")
    portaudio = (root / "_sounddevice_data" / "portaudio-binaries"
                 / ("libportaudioarm64.dll" if arm else "libportaudio64bit.dll"))
    for path in (sndfile, portaudio):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ" + bytes(58) + struct.pack("<I4sH", 64, b"PE\0\0", 0xAA64 if arm else 0x8664))
    return sndfile, portaudio


@pytest.mark.parametrize("arm", [False, True])
def test_child_uses_installed_wheels_only_and_does_not_modify_path(tmp_path, monkeypatch, arm):
    install = tmp_path / "开发 环境" / "Lib" / "site-packages"
    user = tmp_path / "user" / "site-packages"
    unrelated = tmp_path / "project" / "site-packages"
    _wheel_files(unrelated, arm)
    _, portaudio = _wheel_files(install, arm)
    sndfile, missing = _wheel_files(user, arm)
    missing.unlink()
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-arm64" if arm else "win-amd64")
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(install)])
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(user))
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setattr(sys, "path", [str(unrelated), str(user), str(install)])
    monkeypatch.setenv(SNDFILE, str(unrelated / "foreign.dll"))
    monkeypatch.setenv(PORTAUDIO, "relative.dll")
    original = QProcessEnvironment.systemEnvironment()
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "fixture-only")
    monkeypatch.setenv("BANDORI_PLUGIN_RPC_TOKEN", "fixture-only")
    env = native_chat.child_environment()
    assert not env.contains("BANDORI_PLUGIN_COMPONENT_TOKEN") and not env.contains("BANDORI_PLUGIN_RPC_TOKEN")
    assert Path(env.value(SNDFILE)) == sndfile
    assert Path(env.value(PORTAUDIO)) == portaudio
    assert env.value("PATH") == original.value("PATH")
    assert QProcessEnvironment.systemEnvironment().value(PORTAUDIO) == "relative.dll"


@pytest.mark.parametrize(("platform", "frozen"), [("win32", True), ("linux", False), ("darwin", False)])
def test_frozen_and_non_windows_launches_strip_inherited_hints(monkeypatch, platform, frozen):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(site, "getsitepackages", lambda: pytest.fail("unexpected wheel lookup"))
    env = QProcessEnvironment()
    env.insert(SNDFILE, "inherited.dll")
    env.insert(PORTAUDIO, "inherited.dll")
    configure_chat_audio(env)
    assert not env.contains(SNDFILE) and not env.contains(PORTAUDIO)


def test_missing_packages_do_not_fall_back_to_disabled_user_site_or_pythonpath(tmp_path, monkeypatch):
    user = tmp_path / "user" / "site-packages"
    _wheel_files(user)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(site, "getsitepackages", lambda: [])
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setattr(sys, "path", [str(user)])
    env = QProcessEnvironment()
    configure_chat_audio(env)
    assert not env.contains(SNDFILE) and not env.contains(PORTAUDIO)


@pytest.mark.parametrize("arm", [False, True])
def test_windows_frozen_audio_requires_both_bundled_dlls_for_target(tmp_path, arm):
    platform = "win-arm64" if arm else "win-amd64"
    sndfile, portaudio = _wheel_files(tmp_path / "lib", arm)
    validate_bundled_audio(tmp_path, platform)
    sndfile.write_bytes(sndfile.read_bytes()[:-2] + bytes(2))
    with pytest.raises(ValueError, match="architecture"):
        validate_bundled_audio(tmp_path, platform)
    _wheel_files(tmp_path / "lib", arm)
    portaudio.unlink()
    with pytest.raises(ValueError, match="Missing bundled"):
        validate_bundled_audio(tmp_path, platform)


@pytest.mark.parametrize("dev", [True, False])
@pytest.mark.parametrize("broken", [False, True])
def test_rust_owner_sanitizes_both_child_environments_and_validates_pe_headers(tmp_path, dev, broken):
    arm = platform.machine().lower() in ("arm64", "aarch64")
    root = tmp_path / "开发 环境"
    sndfile, port = _wheel_files(root / ".venv" / "Lib" / "site-packages", arm)
    if broken:
        sndfile.write_bytes(sndfile.read_bytes()[:-2] + bytes(2))
        port.write_bytes(b"MZ")
    with running(root, dev=dev) as h:
        h.pet()
        h.call("chat.open", character="anon")
        h.call("config.patch", changes={"compact_ai_window_enabled": True})
        for kind in ("chat", "compact"):
            hints = h.start(h.child(kind))["audio_hints"]
            if dev and not broken and sys.platform == "win32" and sys.maxsize > 2**32:
                assert list(map(Path, hints)) == [sndfile, port]
            else:
                assert hints == [None, None]
