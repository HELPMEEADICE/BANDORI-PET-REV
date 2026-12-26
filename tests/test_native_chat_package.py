"""Exercise Cargo artifact selection without building or launching binaries."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from installer import native_chat


def artifact(path, name="bandori-chat", kind="bin"):
    return dict(
        reason="compiler-artifact",
        target=dict(name=name, kind=[kind]),
        executable=str(path),
    )


def cargo_output(monkeypatch, *events):
    stdout = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
    run = Mock(return_value=SimpleNamespace(stdout=stdout))
    monkeypatch.setattr(native_chat.subprocess, "run", run)
    return run


def test_chat_release_uses_current_cargo_artifact_in_custom_target(tmp_path, monkeypatch):
    target = tmp_path / "输出 目录"
    binary = target / "aarch64-pc-windows-msvc" / "release" / "bandori-chat.exe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    stale = tmp_path / "native" / "pet_backend" / "target" / "release" / binary.name
    stale.parent.mkdir(parents=True)
    stale.touch()
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(stale))
    run = cargo_output(
        monkeypatch,
        artifact(stale, name="bandori-pet-native"),
        artifact(stale, kind="example"),
        artifact(binary),
        dict(reason="build-finished", success=True),
    )
    assert native_chat.build_chat(tmp_path) == binary
    (command,), options = run.call_args
    assert command[:2] == ["cargo", "build"]
    assert command[command.index("--manifest-path") + 1] == str(tmp_path / "native" / "chat" / "Cargo.toml")
    assert command[command.index("-p") + 1] == command[command.index("--bin") + 1] == "bandori-chat"
    assert {"--locked", "--release", "--message-format=json-render-diagnostics"} <= set(command)
    assert options["cwd"] == tmp_path and options["check"]
    assert "env" not in options  # Inherit CARGO_TARGET_DIR and the release toolchain.


@pytest.mark.parametrize("target", [None, "aarch64-apple-darwin", "x86_64-apple-darwin"])
def test_radial_release_uses_its_own_target_artifact(tmp_path, monkeypatch, target):
    binary = tmp_path / "构建目录" / (target or "") / "release" / "bandori-radial"
    binary.parent.mkdir(parents=True)
    binary.touch()
    other = tmp_path / "bandori-chat"
    other.touch()
    monkeypatch.setenv("BANDORI_RUST_RADIAL_EXE", str(other))
    run = cargo_output(monkeypatch, artifact(other), artifact(binary, name="bandori-radial"))
    assert native_chat.build_radial(tmp_path, target=target) == binary
    command = run.call_args.args[0]
    assert command[command.index("-p") + 1] == command[command.index("--bin") + 1] == "bandori-radial"
    assert {"--locked", "--release", "--message-format=json-render-diagnostics"} <= set(command)
    if target:
        assert command[command.index("--target") + 1] == target
    else:
        assert "--target" not in command
    cargo_output(monkeypatch, artifact(other), artifact(binary, name="bandori-radial", kind="example"))
    with pytest.raises(RuntimeError, match="Expected one bandori-radial release"):
        native_chat.build_radial(tmp_path, target=target)


@pytest.mark.parametrize("mode", ["no-binary", "missing", "ambiguous"])
def test_chat_release_never_falls_back_to_earlier_builds(tmp_path, monkeypatch, mode):
    for workspace in ("pet_backend", "chat"):
        stale = tmp_path / "native" / workspace / "target" / "release" / "bandori-chat.exe"
        stale.parent.mkdir(parents=True)
        stale.touch()
    events = {
        "no-binary": [artifact(stale, kind="example")],
        "missing": [artifact(tmp_path / "missing.exe")],
        "ambiguous": [artifact(stale), artifact(tmp_path / "other.exe")],
    }
    cargo_output(monkeypatch, *events[mode])
    with pytest.raises(RuntimeError, match="Expected one bandori-chat release"):
        native_chat.build_chat(tmp_path)


@pytest.mark.parametrize("target", [None, "aarch64-apple-darwin", "x86_64-apple-darwin"])
def test_unix_release_uses_native_executable_and_matches_the_target(tmp_path, monkeypatch, target):
    binary = tmp_path / "native" / "chat" / "target" / (target or "") / "release" / "bandori-chat"
    binary.parent.mkdir(parents=True)
    binary.touch()
    run = cargo_output(monkeypatch, artifact(binary))
    assert native_chat.build_chat(tmp_path, target=target) == binary
    command = run.call_args.args[0]
    if target:
        assert command[command.index("--target") + 1] == target
    else:
        assert "--target" not in command
