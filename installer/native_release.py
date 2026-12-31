"""Collect only the artifacts of the locked release build just invoked."""
from contextlib import contextmanager
import filecmp
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from bandori_core.release_layout import BACKEND_BINARIES, CHAT_BINARIES, EXECUTABLES, PRIVATE_ENTRIES, RETIRED_PROGRAMS


@contextmanager
def frozen_core_path(command, package: Path, checkout: Path):
    """Expose only the fresh bindings and the Python adapters to cx_Freeze."""
    source = checkout / "bandori_core"
    for file in source.rglob("*.py"):
        if file.is_symlink() or not file.resolve().is_relative_to(source.resolve()):
            raise RuntimeError(f"Invalid source in the settings package: {file.name}")
        target = package / file.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file, target)
    if not (package / "__init__.py").is_file():
        raise RuntimeError("The release is missing the settings package")
    previous = command.path
    command.path = [str(package.parent), *(previous or sys.path)]
    try:
        yield
    finally:
        command.path = previous


def check_frozen_extensions(destination: Path, bindings: list[Path]) -> None:
    expected = {path.name: path for path in bindings}
    installed = {p.name: p for p in destination.iterdir() if p.suffix.lower() in {".pyd", ".so"}}
    if installed.keys() != expected.keys():
        raise RuntimeError(f"Unexpected frozen binding set: {sorted(installed.keys() ^ expected.keys())}")
    # Unix packagers may rewrite loader paths. PE extension modules must match
    # Cargo's staged binaries byte-for-byte regardless of a stale local ABI.
    for name, path in installed.items():
        if path.suffix == ".pyd" and not filecmp.cmp(path, expected[name], shallow=False):
            raise RuntimeError(f"Stale frozen binding: {name}")


@contextmanager
def qt_runtime_wheel(finder):
    """Keep cx_Freeze's Qt hooks and PE imports in charge of Windows DLLs.

    cx_Freeze 8.7 maps each import to the last distribution in a set. All
    three PySide6 wheels claim the same import. Choosing Addons or Essentials
    copies its entire RECORD, including Designer, WebEngine and QML tooling.
    Resolve just this ambiguity for this single-threaded build. Never edit
    the virtual environment or strip files from the completed installation.
    """
    original = finder.packages_distributions

    def distributions():
        packages = original()
        if "PySide6" in packages.get("PySide6", ()):
            return {**packages, "PySide6": ["PySide6"]}
        return packages

    finder.packages_distributions = distributions
    try:
        yield
    finally:
        finder.packages_distributions = original


def validate_msi(path: Path, msi) -> None:
    """Read the compiled installer database, without registering or installing it."""
    db = msi.OpenDatabase(str(path.resolve(strict=True)), msi.MSIDBOPEN_READONLY)

    def column(query):
        view = db.OpenView(query)
        try:
            view.Execute(None)
            while row := view.Fetch():
                yield row.GetString(1)
        finally:
            view.Close()

    try:
        shortcuts = list(column("SELECT Target FROM Shortcut WHERE Shortcut = 'BandoriPetStart'"))
        if shortcuts != ["[TARGETDIR]BandoriPet.exe"]:
            raise RuntimeError("The MSI shortcut must start the Rust host")
        programs = {name.split("|")[-1] for name in column("SELECT FileName FROM File")}
        if {name + ".exe" for name in EXECUTABLES} - programs:
            raise RuntimeError("The MSI is missing a required application component")
        if {name + ".exe" for name in RETIRED_PROGRAMS} & programs:
            raise RuntimeError("The MSI still includes a retired Python runtime")
    finally:
        db.Close()


def check_output(output: Path, checkout: Path) -> None:
    """Reject unsafe destinations before cx_Freeze recursively empties them."""
    destination = output.resolve()
    root = checkout.resolve()
    if root.is_relative_to(destination) or output.is_symlink() or getattr(output, "is_junction", lambda: False)():
        raise RuntimeError(f"Unsafe freeze destination: {output}")
    if not destination.exists():
        return
    if not destination.is_dir():
        raise RuntimeError(f"Expected a build directory: {output}")
    for name in PRIVATE_ENTRIES:
        path = destination / name
        if path.exists() or path.is_symlink():
            raise RuntimeError(f"User data in build destination: {name}. Select a clean build directory.")
    models = destination / "models"
    if models.is_symlink() or (models.exists() and (not models.is_dir() or any(models.iterdir()))):
        raise RuntimeError("User models in build destination. Select a clean build directory.")
    if any(destination.iterdir()) and not (
        (destination / ".bandoripet-managed-files").is_file()
        or (destination.parent == root / "BUILD" and destination.name.startswith("BANDORI-PET-REV-RELEASE-"))
    ):
        raise RuntimeError(f"Refusing to clear unrelated files from {output}")


def check_mac_bundle(bundle: Path) -> None:
    """cx_Freeze removes this directory before copying a new macOS bundle."""
    if bundle.is_symlink():
        raise RuntimeError(f"Unsafe macOS bundle destination: {bundle}")
    if not bundle.exists():
        return
    contents = bundle / "Contents"
    info = contents / "Info.plist"
    if not info.is_file() or info.is_symlink() or contents.is_symlink():
        raise RuntimeError(f"Refusing to replace an unrelated bundle: {bundle}")
    with info.open("rb") as stream:
        metadata = plistlib.load(stream)
    if metadata.get("CFBundleIdentifier") != "com.bandori.pet.rev":
        raise RuntimeError(f"Refusing to replace an unrelated bundle: {bundle}")
    for folder in (contents / "MacOS", contents / "Resources"):
        if folder.is_symlink():
            raise RuntimeError(f"Unsafe macOS bundle directory: {folder}")
        for name in PRIVATE_ENTRIES:
            path = folder / name
            if path.exists() or path.is_symlink():
                raise RuntimeError(f"User data in macOS bundle: {name}")
        # cx_Freeze links MacOS/models to Resources/models.
        models = folder / "models"
        if models.is_symlink() and (
            folder.name != "MacOS" or models.resolve() != contents.resolve() / "Resources" / "models"
        ):
            raise RuntimeError(f"Unexpected model symlink in macOS bundle: {models}")
        if models.exists() and (not models.is_dir() or any(models.iterdir())):
            raise RuntimeError("User models in macOS bundle")


def _compile(root, workspace, programs, target, *, assets=False, only_bin=None):
    manifest = root / "native" / workspace / "Cargo.toml"
    command = ["cargo", "build", "--release", "--locked", "--manifest-path", str(manifest),
               "--message-format=json-render-diagnostics"]
    for package in dict.fromkeys(pkg for pkg, _ in programs.values()):
        command.extend(["-p", package])
    expected = {name: [] for name in programs}
    if assets:
        # Both workspaces also build this crate as an rlib with different
        # dependency features. Sharing their cdylib output path can make a
        # fresh Cargo build promote the other workspace's DLL via a hardlink.
        shared = os.environ.get("CARGO_TARGET_DIR")
        target_root = root / shared if shared else manifest.parent / "target"
        asset_target = (target_root / "pet-assets-ffi").resolve()
        command.extend(["-p", "pet-assets", "--lib", "--target-dir", str(asset_target)])
        expected["pet_assets"] = []
    if only_bin:
        command.extend(["--bin", only_bin])
    if target:
        command.extend(["--target", target])
    result = subprocess.run(command, cwd=root, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event.get("reason") != "compiler-artifact":
            continue
        artifact = event["target"]
        name = artifact["name"]
        if name in programs and "bin" in artifact["kind"] and event.get("executable"):
            expected[name].append(root / event["executable"])
        elif assets and name == "pet_assets" and "cdylib" in artifact["kind"]:
            expected[name].extend(
                root / file for file in event["filenames"] if Path(file).suffix in {".dll", ".so", ".dylib"}
            )
    artifacts = {}
    for name, paths in expected.items():
        if len(paths) != 1 or not paths[0].is_file():
            raise RuntimeError(f"Expected one {name} release binary from {manifest}, got {paths}")
        source = paths[0]
        if name == "pet_assets" and not source.resolve().is_relative_to(asset_target):
            raise RuntimeError("Unexpected pet-assets library outside its private release target")
        installed = source.name if name == "pet_assets" else programs[name][1] + source.suffix
        artifacts[installed] = source
    return artifacts


def build_release(root: Path, *, target: str | None = None) -> dict[str, Path]:
    backend = _compile(root, "pet_backend", BACKEND_BINARIES, target)
    chat = _compile(root, "chat", CHAT_BINARIES, target)
    assets = _compile(root, "pet_backend", {}, target, assets=True)
    if backend.keys() & chat.keys() or (backend.keys() | chat.keys()) & assets.keys():
        raise RuntimeError("Conflicting native release filenames")
    return {**backend, **chat, **assets}


def build_host(root: Path, name: str, target: str | None) -> Path:
    """Compatibility API for tools building individual Chat or radial binaries."""
    programs = {name: CHAT_BINARIES[name]}
    return next(iter(_compile(root, "chat", programs, target, only_bin=name).values()))
