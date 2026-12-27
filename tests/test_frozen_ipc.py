"""The build probe must not succeed by importing an extension from the checkout."""
from importlib.machinery import EXTENSION_SUFFIXES
import os
from pathlib import Path
import shutil
import subprocess
import sys

from bandori_core import _pet_ipc


ROOT = Path(__file__).resolve().parents[1]


def probe(*args):
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, ROOT / "tools/smoke_frozen_ipc.py", *args],
                          cwd=ROOT, env=env, capture_output=True, timeout=40)


def test_source_probe_exercises_exact_binary_and_rejects_an_ambiguous_package(tmp_path):
    package = tmp_path / "lib" / "bandori_core"
    package.mkdir(parents=True)
    for module in ("__init__", "app_info", "ipc_bus", "mapped_memory", "process_utils", "shared_memory_ipc"):
        shutil.copyfile(ROOT / "bandori_core" / (module + ".py"), package / (module + ".py"))
    binary = Path(_pet_ipc.__file__)
    fresh = package / binary.name
    shutil.copyfile(binary, fresh)
    result = probe("--extension", fresh)
    assert result.returncode == 0, result.stderr
    assert b"Rust IPC probe passed (extension)" in result.stdout
    stale = next(p for suffix in EXTENSION_SUFFIXES if (p := package / ("_pet_ipc" + suffix)) != fresh)
    shutil.copyfile(binary, stale)
    result = probe(tmp_path)
    assert result.returncode != 0 and b"Expected one _pet_ipc extension" in result.stderr


def test_package_probe_cannot_resolve_a_missing_extension_from_pythonpath(tmp_path):
    result = probe(tmp_path)
    assert result.returncode != 0 and b"Expected one _pet_ipc extension" in result.stderr
