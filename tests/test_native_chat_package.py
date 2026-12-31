"""Exercise Cargo artifact selection without building or launching binaries."""

from io import BytesIO
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bandori_core.release_layout import EXECUTABLES, NATIVE_PROGRAMS, PRIVATE_ENTRIES
from installer import native_chat, native_release
from tools import build_ipc, smoke_msi_payload


def artifact(path, name="bandori-chat", kind="bin"):
    return dict(
        reason="compiler-artifact",
        target=dict(name=name, kind=[kind]),
        executable=str(path),
    )


def cargo_output(monkeypatch, *events):
    stdout = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
    run = Mock(return_value=SimpleNamespace(stdout=stdout))
    monkeypatch.setattr(native_release.subprocess, "run", run)
    return run


def test_release_and_side_by_side_builds_preserve_the_source_extensions(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    source = root / "bandori_core"
    source.mkdir()
    (source / "__init__.py").write_text("# adapter", encoding="utf-8")
    stale = source / "_pet_llm.pyd"
    stale.write_bytes(b"previous development build")
    (source / "_pet_audio.pyd").write_bytes(b"test-only")
    (source / "personal.json").write_bytes(b"private")
    library = root / "new.dll"
    library.write_bytes(b"release artifact")
    monkeypatch.setattr(build_ipc, "ROOT", root)
    event = dict(artifact(library, "_pet_llm", "cdylib"), filenames=[str(library)])
    cargo_output(monkeypatch, event)
    extension = build_ipc.Extension("pet-llm-python", "_pet_llm", "rust-pet-llm")
    development, = build_ipc.build_many([extension], side_by_side=True)
    assert development.parent == build_ipc.development_directory()
    development.write_bytes(b"side-by-side development build")
    package = root / "冻结 副本" / "bandori_core"
    package.parent.mkdir()
    with pytest.raises(ValueError, match="side-by-side"):
        build_ipc.build_many([extension], side_by_side=True, staging=package)
    binding, = build_ipc.build_many([extension], staging=package)
    assert binding.parent == package and binding.read_bytes() == b"release artifact"
    with pytest.raises(ValueError, match="new bandori_core"):
        build_ipc.build_many([extension], staging=package)
    command = SimpleNamespace(path=[str(root)])
    with native_release.frozen_core_path(command, package, root):
        assert command.path == [str(package.parent), str(root)]
        assert {f.name for f in package.iterdir()} == {"__init__.py", binding.name}
    assert command.path == [str(root)]
    assert stale.read_bytes() == b"previous development build"
    assert development.read_bytes() == b"side-by-side development build"


def test_frozen_extension_audit_rejects_extra_or_replaced_binaries(tmp_path):
    expected = tmp_path / "_pet_llm.pyd"
    expected.write_bytes(b"new")
    dest = tmp_path / "frozen"
    dest.mkdir()
    actual = dest / expected.name
    actual.write_bytes(expected.read_bytes())
    native_release.check_frozen_extensions(dest, [expected])
    actual.write_bytes(b"stale")
    with pytest.raises(RuntimeError, match="Stale"):
        native_release.check_frozen_extensions(dest, [expected])
    (dest / "_pet_audio.pyd").write_bytes(b"test-only")
    with pytest.raises(RuntimeError, match="Unexpected"):
        native_release.check_frozen_extensions(dest, [expected])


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


@pytest.mark.parametrize("target,suffix,assets", [
    (None, ".exe", "pet_assets.dll"),
    ("x86_64-unknown-linux-gnu", "", "libpet_assets.so"),
    ("aarch64-apple-darwin", "", "libpet_assets.dylib"),
])
def test_release_collects_exact_artifacts_from_both_locked_builds(tmp_path, monkeypatch, target, suffix, assets):
    folder = tmp_path / "release" / (target or "win")
    folder.mkdir(parents=True)
    shared = "自定义 release" if target else None
    if shared:
        monkeypatch.setenv("CARGO_TARGET_DIR", shared)
    else:
        monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    isolated = tmp_path / (shared or "native/pet_backend/target") / "pet-assets-ffi"
    isolated.mkdir(parents=True)
    outputs = []
    for programs in (native_release.BACKEND_BINARIES, native_release.CHAT_BINARIES, {}):
        events = []
        for name in programs:
            binary = folder / f"{name}{suffix}"
            binary.touch()
            events.extend([artifact(binary, name, "example"), artifact(binary, name)])
        # The shared directory contains a valid, but ambiguous, dependency DLL.
        library = (folder if programs else isolated) / assets
        library.touch()
        event = artifact(None, "pet_assets")
        event.update(executable=None, filenames=[str(library), str(library.with_suffix(".rlib"))])
        event["target"]["kind"] = ["rlib", "cdylib"]
        events.append(event)
        outputs.append(SimpleNamespace(stdout="\n".join(map(json.dumps, events))))
    run = Mock(side_effect=outputs)
    monkeypatch.setattr(native_release.subprocess, "run", run)
    result = native_release.build_release(tmp_path, target=target)
    assert set(result) == {name + suffix for name in NATIVE_PROGRAMS} | {assets}
    assert result["BandoriPet" + suffix] == folder / ("BandoriPet" + suffix)
    assert result["chat_process" + suffix] == folder / ("bandori-chat" + suffix)
    assert result[assets] == isolated / assets
    assert set(EXECUTABLES) - set(NATIVE_PROGRAMS) == {"settings_process", "plugin_worker"}
    backend, chat, ffi = [call.args[0] for call in run.call_args_list]
    for command in (backend, chat, ffi):
        assert {"--locked", "--release", "--message-format=json-render-diagnostics"} <= set(command)
        if target:
            assert command[command.index("--target") + 1] == target
    assert {"bandori-host", "bandori-lua-worker", "bandori-wasm-worker"} <= set(backend)
    assert chat.count("pet-agent-cli") == 1
    assert "pet-assets" not in backend and "pet-assets" not in chat
    assert ffi.count("-p") == 1 and ffi[ffi.index("-p") + 1] == "pet-assets"
    assert "--lib" in ffi and Path(ffi[ffi.index("--target-dir") + 1]) == isolated.resolve()


def test_release_rejects_library_reported_outside_private_target(tmp_path, monkeypatch):
    old = tmp_path / "stale" / "libpet_assets.so"
    old.parent.mkdir()
    old.touch()
    event = artifact(None, "pet_assets")
    event.update(executable=None, filenames=[str(old)])
    event["target"]["kind"] = ["rlib", "cdylib"]
    cargo_output(monkeypatch, event)
    with pytest.raises(RuntimeError, match="outside its private release target"):
        native_release._compile(tmp_path, "pet_backend", {}, None, assets=True)


def test_msi_payload_matches_all_long_names_and_contents(tmp_path, monkeypatch):
    directories = [("data", "TARGETDIR", "LANG~1|语言 文件:SOURCE")]
    rows = {
        "Directory": directories,
        "Component": [("one", "TARGETDIR"), ("two", "data")],
        "File": [("exe", "one", "BANDOR~1.EXE|BandoriPet.exe", "2"),
                 ("text", "two", "A~1.JSO|中文.json", "4")],
        "Media": [("#distfiles", "2")],
    }
    monkeypatch.setattr(smoke_msi_payload, "_rows", lambda db, query: db[query.split()[-1]])
    files = smoke_msi_payload._destinations(rows)
    assert files == {"exe": (Path("BandoriPet.exe"), 2), "text": (Path("语言 文件/中文.json"), 4)}
    (tmp_path / "语言 文件").mkdir()
    (tmp_path / "语言 文件/中文.json").write_bytes(b"data")
    (tmp_path / "BandoriPet.exe").write_bytes(b"MZ")
    listing = "Path = text\r\nSize = 4\r\nPath = exe\r\nSize = 2\r\n"
    smoke_msi_payload._compare(BytesIO(b"dataMZ"), listing, files, tmp_path.resolve())
    for broken in (b"dataXX", b"dat", b"dataMZx"):
        with pytest.raises(ValueError):
            smoke_msi_payload._compare(BytesIO(broken), listing, files, tmp_path.resolve())
    for invalid in ("", listing.replace("exe", "text"), listing.replace("4", "9")):
        with pytest.raises(ValueError):
            smoke_msi_payload._compare(BytesIO(b"dataMZ"), invalid, files, tmp_path.resolve())
    for parent, name in [("data", "loop"), ("other", "other"), ("TARGETDIR", r"bad|\outside")]:
        directories[0] = ("data", parent, name)
        with pytest.raises(ValueError):
            smoke_msi_payload._destinations(rows)


@pytest.mark.parametrize("name", ["", ".", "..", r"..\file", "x/y", "C:x", "FILE~1|d:stream"])
def test_msi_payload_rejects_unsafe_file_names(name):
    with pytest.raises(ValueError):
        smoke_msi_payload._long_name(name)


@pytest.mark.parametrize("entry", [*PRIVATE_ENTRIES, "models/custom.model"])
def test_build_never_clears_a_used_installation(tmp_path, entry):
    build = tmp_path / "BUILD" / "BANDORI-PET-REV-RELEASE-WIN-AMD64"
    build.mkdir(parents=True)
    (build / ".bandoripet-managed-files").write_text("BandoriPet.exe\n", encoding="utf-8")
    native_release.check_output(build, tmp_path)
    private = build / entry
    private.parent.mkdir(exist_ok=True)
    private.write_bytes(b"personal")
    with pytest.raises(RuntimeError, match="User"):
        native_release.check_output(build, tmp_path)
    assert private.read_bytes() == b"personal"


def test_freeze_refuses_checkout_parent_and_unknown_nonempty_build_directories(tmp_path):
    output = tmp_path / "other"
    output.mkdir()
    (output / "personal.txt").touch()
    for folder in (tmp_path, tmp_path.parent, output):
        with pytest.raises(RuntimeError, match="Unsafe|Refusing"):
            native_release.check_output(folder, tmp_path)


@pytest.mark.parametrize("entry", (*PRIVATE_ENTRIES, "models/model.moc3"))
@pytest.mark.parametrize("folder", ("MacOS", "Resources"))
def test_mac_bundle_rebuild_rejects_legacy_data_in_both_locations(tmp_path, folder, entry):
    app = tmp_path / "测试 应用.app"
    native_release.check_mac_bundle(app)
    contents = app / "Contents"
    contents.mkdir(parents=True)
    metadata = contents / "Info.plist"
    metadata.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.unknown"}))
    with pytest.raises(RuntimeError, match="unrelated"):
        native_release.check_mac_bundle(app)
    metadata.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.bandori.pet.rev"}))
    (contents / "Resources/models").mkdir(parents=True)
    native_release.check_mac_bundle(app)
    path = contents / folder / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"private")
    with pytest.raises(RuntimeError, match="User"):
        native_release.check_mac_bundle(app)
    assert path.read_bytes() == b"private"
