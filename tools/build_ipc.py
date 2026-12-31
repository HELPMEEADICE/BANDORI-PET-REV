"""Build and install pet-ipc for this interpreter, explicitly, before launch.

Native builds use the running Python's architecture (including a Python run
under Rosetta). Importing any application module never invokes this script.
"""
import argparse
import importlib.machinery
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "native/pet_backend/Cargo.toml"


class Extension(NamedTuple):
    crate: str
    module: str
    backend: str


def build(*, release=True, target=None, crate="pet-ipc-python", module="_pet_ipc", backend="rust-pet-ipc"):
    """Preserve the single-extension API used by setup.py and build_*.py."""
    return build_many([Extension(crate, module, backend)], release=release, target=target)[0]


def development_directory():
    tag = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    return ROOT / ".runtime" / "python-extensions" / tag / "bandori_core"


def build_many(
    extensions: list[Extension], *, release=True, target=None, side_by_side=False, staging: Path | None = None
) -> list[Path]:
    """Install to the checkout, the selected interpreter, or a fresh packaging directory."""
    if staging is not None:
        if side_by_side:
            raise ValueError("Choose a packaging directory or side-by-side development extensions")
        if staging.name != "bandori_core" or staging.exists() or staging.is_symlink():
            raise ValueError("Packaging requires a new bandori_core directory")
    libraries = {ext.module: [] for ext in extensions}
    if not extensions or len(libraries) != len(extensions):
        raise ValueError("Expected a nonempty set of distinct extensions")
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        raise RuntimeError("Use the supported GIL-enabled CPython 3.10+ build")
    if sys.version_info < (3, 10):
        raise RuntimeError("Native extensions require CPython 3.10+")
    if target is None and sys.platform == "darwin":
        machine = platform.machine().lower()
        target = ("aarch64" if machine in {"arm64", "aarch64"} else "x86_64") + "-apple-darwin"
    args = ["cargo", "build", "--manifest-path", str(MANIFEST),
            "--locked", "--message-format=json-render-diagnostics"]
    for ext in extensions:
        args.extend(["-p", ext.crate])
    if release:
        args.append("--release")
    if target:
        args.extend(["--target", target])
    env = os.environ.copy()
    env["PYO3_PYTHON"] = sys.executable
    env["PYO3_BUILD_EXTENSION_MODULE"] = "1"
    # Cargo's JSON artifacts resolve custom target directories and target triples.
    result = subprocess.run(args, cwd=ROOT, env=env, encoding="utf-8", stdout=subprocess.PIPE, check=True)
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if message.get("reason") == "compiler-artifact":
            module = message["target"]["name"]
            if module in libraries:
                libraries[module].extend(
                    path for path in map(Path, message["filenames"]) if path.suffix in {".dll", ".so", ".dylib"}
                )
    # Validate every target before replacing any previously installed extension.
    for ext in extensions:
        found = libraries[ext.module]
        if len(found) != 1 or not found[0].is_file():
            raise RuntimeError(f"Expected one {ext.crate} extension artifact, got {found}")
    package = development_directory() if side_by_side else ROOT / "bandori_core"
    if staging is not None:
        staging.mkdir(mode=0o700)
        package = staging
    elif side_by_side:
        if package.resolve() != package:
            raise RuntimeError("Development extension directory must not be redirected")
        package.mkdir(parents=True, exist_ok=True)
        if any(p.is_symlink() or not p.is_file() or not p.name.startswith("_pet_")
               or p.suffix not in {".pyd", ".so"} for p in package.iterdir()):
            raise RuntimeError("Development extension directory contains unexpected files")
    return [_install(ext, libraries[ext.module][0], package) for ext in extensions]


def _install(ext: Extension, library: Path, package: Path) -> Path:
    module, backend = ext.module, ext.backend
    suffix = ".pyd" if sys.platform == "win32" else ".abi3.so"
    destination = package / (module + suffix)
    # Do not let an older interpreter-specific extension mask the fresh build.
    for extension in importlib.machinery.EXTENSION_SUFFIXES:
        stale = destination.parent / (module + extension)
        if stale != destination and stale.exists():
            stale.unlink()
    shutil.copy2(library, destination)
    if module == "_pet_ipc":
        # Older queue-only extensions use the same BACKEND identifier.
        if __package__:
            from .smoke_frozen_ipc import smoke
        else:
            from smoke_frozen_ipc import smoke
        smoke(destination, extension=True)
    else:
        subprocess.run([sys.executable, "-ISB", "-c", (
            "import importlib.util; "
            f"spec = importlib.util.spec_from_file_location({module!r}, {str(destination)!r}); "
            f"{module} = importlib.util.module_from_spec(spec); spec.loader.exec_module({module}); "
            f"assert {module}.BACKEND == {backend!r}; print({module}.__file__)"
        )], cwd=ROOT, check=True)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--target", help="Cargo target; must match this Python interpreter")
    options = parser.parse_args()
    build(release=not options.debug, target=options.target)
