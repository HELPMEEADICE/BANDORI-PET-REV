import json
import sys
from unittest.mock import Mock

import pytest

from tools import build_db, build_extensions, build_ipc, smoke_frozen_ipc


def _artifact(name, *files):
    return json.dumps({
        "reason": "compiler-artifact",
        "target": {"name": "_pet_" + name},
        "filenames": list(map(str, files)),
    })


@pytest.fixture
def cargo(monkeypatch, tmp_path):
    (tmp_path / "bandori_core").mkdir()
    monkeypatch.setattr(build_ipc, "ROOT", tmp_path)
    process = Mock()
    monkeypatch.setattr(build_ipc, "subprocess", process)
    return process.run


def test_batch_build_validates_and_installs_selected_modules(cargo, tmp_path, monkeypatch):
    smoke = Mock()
    monkeypatch.setattr(smoke_frozen_ipc, "smoke", smoke)
    ipc, db = tmp_path / "ipc.dll", tmp_path / "db.so"
    ipc.write_bytes(b"ipc")
    db.write_bytes(b"db")
    cargo.return_value.stdout = "\n".join((
        _artifact("db", db, "db.rmeta"),
        '{"reason":"build-finished"}',
        _artifact("unrequested", "other.dylib"),
        _artifact("ipc", ipc, "ipc.pdb"),
    ))
    build_extensions.main(["--debug", "--target", "custom", "ipc", "db"])
    build, verify = cargo.call_args_list
    args = build.args[0]
    assert args[:2] == ["cargo", "build"]
    assert "--locked" in args and "--release" not in args
    assert args[-6:] == ["-p", "pet-ipc-python", "-p", "pet-db-python", "--target", "custom"]
    assert build.kwargs["env"]["PYO3_PYTHON"] == sys.executable
    assert build.kwargs["env"]["PYO3_BUILD_EXTENSION_MODULE"] == "1"
    suffix = ".pyd" if sys.platform == "win32" else ".abi3.so"
    package = tmp_path / "bandori_core"
    smoke.assert_called_once_with(package / ("_pet_ipc" + suffix), extension=True)
    assert "rust-pet-db" in verify.args[0][-1]
    assert (package / ("_pet_ipc" + suffix)).read_bytes() == b"ipc"
    assert (package / ("_pet_db" + suffix)).read_bytes() == b"db"


@pytest.mark.parametrize("files", [(), ("missing.dll",), ("one.dll", "two.dylib")])
def test_invalid_artifact_set_keeps_previous_installation(cargo, tmp_path, files):
    suffix = ".pyd" if sys.platform == "win32" else ".abi3.so"
    previous = tmp_path / "bandori_core" / ("_pet_ipc" + suffix)
    previous.write_bytes(b"old")
    new = tmp_path / "new.dll"
    new.write_bytes(b"ipc")
    candidates = [tmp_path / name for name in files]
    if len(candidates) > 1:
        for candidate in candidates:
            candidate.write_bytes(b"db")
    cargo.return_value.stdout = _artifact("ipc", new) + "\n" + _artifact("db", *candidates)
    with pytest.raises(RuntimeError, match="Expected one pet-db-python"):
        build_extensions.main(["ipc", "db"])
    assert previous.read_bytes() == b"old"
    assert list(previous.parent.iterdir()) == [previous]


def test_default_set_matches_all_bindings(monkeypatch):
    build = Mock()
    monkeypatch.setattr(build_extensions, "build_many", build)
    build_extensions.main(["--debug"])
    extensions = build.call_args.args[0]
    crates = build_ipc.MANIFEST.parent / "crates"
    assert sorted(ext.crate for ext in extensions) == sorted(path.name for path in crates.glob("pet-*-python"))


def test_single_build_still_returns_release_path(cargo, tmp_path):
    db = tmp_path / "db.dylib"
    db.write_bytes(b"db")
    cargo.return_value.stdout = _artifact("db", db)
    path = build_db.build()
    assert path.read_bytes() == b"db"
    assert "--release" in cargo.call_args_list[0].args[0]


@pytest.mark.parametrize("machine,target", [("arm64", "aarch64"), ("x86_64", "x86_64")])
def test_macos_uses_interpreter_architecture(cargo, tmp_path, monkeypatch, machine, target):
    monkeypatch.setattr(build_ipc, "sys", Mock(platform="darwin", version_info=sys.version_info))
    monkeypatch.setattr(build_ipc.platform, "machine", lambda: machine)
    db = tmp_path / "db.dylib"
    db.write_bytes(b"db")
    cargo.return_value.stdout = _artifact("db", db)
    build_extensions.main(["--debug", "db"])
    assert cargo.call_args_list[0].args[0][-2:] == ["--target", f"{target}-apple-darwin"]


def test_side_by_side_build_keeps_existing_extensions_and_rejects_python_sources(cargo, tmp_path, monkeypatch):
    monkeypatch.setattr(smoke_frozen_ipc, "smoke", Mock())
    library = tmp_path / "ipc.dll"
    library.write_bytes(b"new")
    existing = tmp_path / "bandori_core" / "_pet_ipc.pyd"
    existing.write_bytes(b"existing")
    cargo.return_value.stdout = _artifact("ipc", library)
    build_extensions.main(["--side-by-side", "ipc"])
    side = build_ipc.development_directory()
    assert list(side.iterdir())[0].read_bytes() == b"new"
    assert existing.read_bytes() == b"existing"
    (side / "config_manager.py").touch()
    with pytest.raises(RuntimeError, match="unexpected files"):
        build_extensions.main(["--side-by-side", "ipc"])
    assert existing.read_bytes() == b"existing"


def test_runtime_selection_never_builds_developer_only_modules(monkeypatch):
    build = Mock()
    monkeypatch.setattr(build_extensions, "build_many", build)
    build_extensions.main(["--runtime-only"])
    assert [e.module for e in build.call_args.args[0]] == [
        "_pet_" + n for n in build_extensions.RUNTIME_NAMES
    ]
    for developer_only in ("audio", "screen"):
        assert developer_only in build_extensions.NAMES and developer_only not in build_extensions.RUNTIME_NAMES
        with pytest.raises(SystemExit):
            build_extensions.main(["--runtime-only", developer_only])
