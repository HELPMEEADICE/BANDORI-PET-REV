"""Validate frozen builds and collect the exact installer set for a release."""

import argparse
from contextlib import contextmanager
import hashlib
import os
import platform
import re
import shutil
import struct
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bandori_audio.chat_libraries import validate_bundled_audio  # noqa: E402
from bandori_core.app_info import APP_VERSION  # noqa: E402
from bandori_core.release_layout import EXECUTABLES, NATIVE_PROGRAMS, PRIVATE_ENTRIES  # noqa: E402

TARGETS = ("windows", "linux", "macos")
ARCHES = ("x86_64", "aarch64")
RESOURCES = (
    ".bandoripet-managed-files", "audio_reference", "band.json", "band_logo",
    "revue_starlight_characters", "revue_starlight_audio_reference",
    "revue_starlight_band.json", "revue_starlight_outfit.json",
    "characters", "events", "lang", "outfit.json", "pixels",
)
# wayland.installer resolves these paths relative to the frozen launcher.
WAYLAND_RESOURCES = (
    "installer/linux/wayland/bandoripet-overlays.kwinrule",
    "installer/linux/wayland/kwin/metadata.json",
    "installer/linux/wayland/kwin/contents/code/main.js",
    "installer/linux/wayland/gnome/bandoripet-wayland@bandoripet/metadata.json",
    "installer/linux/wayland/gnome/bandoripet-wayland@bandoripet/extension.js",
)
USER_DATA = PRIVATE_ENTRIES
ASSET_LIBRARIES = {"windows": "pet_assets.dll", "linux": "libpet_assets.so", "macos": "libpet_assets.dylib"}


def validate_version(version=APP_VERSION, tag=None):
    # MSI accepts three numeric components; all outputs share this version.
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"APP_VERSION must be major.minor.patch: {version!r}")
    major, minor, patch = map(int, version.split("."))
    if major > 255 or minor > 255 or patch > 65535:
        raise ValueError(f"APP_VERSION exceeds Windows Installer limits: {version}")
    if tag is not None and tag not in (version, f"v{version}"):
        raise ValueError(f"Release tag {tag!r} does not match APP_VERSION={version}")
    return version


def installer_names(target, arch, version=APP_VERSION):
    prefix = f"BandoriPet-{version}-"
    if target == "windows":
        suffix = "win-x86_64" if arch == "x86_64" else "win-arm64"
        return [prefix + suffix + ext for ext in (".zip", ".msi", "-setup.exe")]
    if target == "linux":
        return [prefix + f"linux-{arch}" + ext for ext in (".AppImage", ".deb", ".rpm", ".tar.gz", ".zip")]
    mac_arch = "x86_64" if arch == "x86_64" else "arm64"
    return [prefix + f"macos-{mac_arch}" + ext for ext in (".dmg", ".zip")]


def validate_ipc_extension(directory, target, arch):
    """Require the Rust IPC extension and verify the frozen target architecture."""
    return validate_native_extension(directory, target, arch, "_pet_ipc", "IPC")


def validate_db_extension(directory, target, arch):
    """The database extension is mandatory on every release architecture."""
    return validate_native_extension(directory, target, arch, "_pet_db", "database")


def validate_audio_runtime(directory, target, arch):
    """The native speech engine loads audio libraries directly."""
    suffix = ".pyd" if target == "windows" else ".so"
    if any(directory.rglob("*_pet_audio*" + suffix)):
        raise ValueError("Developer-only audio binding must not be packaged")
    if target == "windows":
        validate_bundled_audio(directory, "win-arm64" if arch == "aarch64" else "win-amd64")


def validate_config_extension(directory, target, arch):
    return validate_native_extension(directory, target, arch, "_pet_config", "config")


def validate_service_extensions(directory, target, arch):
    suffix = ".pyd" if target == "windows" else ".so"
    if any(directory.rglob("*_pet_screen*" + suffix)):
        raise ValueError("Developer-only screen binding must not be packaged")
    for service in ("scheduler", "process", "update", "plugin", "llm", "mcp"):
        validate_native_extension(directory, target, arch, f"_pet_{service}", service)


def validate_native_extension(directory, target, arch, module, label):
    suffix = ".pyd" if target == "windows" else ".so"
    extensions = list(directory.rglob("*" + module + "*" + suffix))
    if len(extensions) != 1 or extensions[0].stat().st_size == 0:
        raise ValueError(f"Expected one Rust {label} extension in {directory}, got {extensions}")
    path = extensions[0]
    with path.open("rb") as binary:
        header = binary.read(64)
        if target == "windows":
            if len(header) < 64 or header[:2] != b"MZ":
                raise ValueError(f"Invalid {label} extension: {path}")
            binary.seek(struct.unpack_from("<I", header, 60)[0])
            pe = binary.read(6)
            expected = 0x8664 if arch == "x86_64" else 0xAA64
            if len(pe) != 6 or struct.unpack("<4sH", pe) != (b"PE\0\0", expected):
                raise ValueError(f"Wrong {label} extension architecture: {path}")
        elif target == "linux":
            expected = 62 if arch == "x86_64" else 183
            if len(header) < 20 or header[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", header, 18)[0] != expected:
                raise ValueError(f"Wrong {label} extension architecture: {path}")
        else:
            expected = 0x01000007 if arch == "x86_64" else 0x0100000C
            if len(header) < 8 or header[:4] != b"\xcf\xfa\xed\xfe" or struct.unpack_from("<I", header, 4)[0] != expected:
                raise ValueError(f"Wrong {label} extension architecture (thin Mach-O required): {path}")
    return path


def validate_no_asr_payload(directory):
    """A reused freeze directory can contain downloads from a local test run."""
    for relative in (".runtime/asr", ".runtime/asr-server"):
        if (directory / relative).exists():
            raise ValueError(f"ASR runtime data must not be packaged: {relative}")
    for path in directory.rglob("*.safetensors*"):
        raise ValueError(f"ASR weights must not be packaged: {path}")


def validate_build(directory, target, arch):
    validate_no_asr_payload(directory)
    if target == "windows":
        qt = directory / "lib" / "PySide6"
        for development in ("plugins/designer", "Qt6Designer.dll", "Qt6WebEngineCore.dll"):
            if (qt / development).exists():
                raise ValueError(f"Unexpected Qt development dependency: {development}")
    for name in ("radial_menu_process", "radial_menu_process.exe"):
        if (directory / name).exists():
            raise ValueError(f"Retired Qt menu must not be packaged: {name}")
    for retired in ("pet_process", "pet_process.exe", "lib/lupa"):
        if (directory / retired).exists():
            raise ValueError(f"Retired Python runtime must not be packaged: {retired}")
    for relative in ("third_party/Live2D-v2-Lua", "custom_hit_area_state.ljbc", "live2d_platform_manager_override.ljbc"):
        if (directory / relative).exists():
            raise ValueError(f"Retired renderer payload must not be packaged: {relative}")
    for name in (*RESOURCES, "models"):
        if not (directory / name).exists():
            raise ValueError(f"Missing frozen resource: {directory / name}")
    if target == "linux":
        for name in WAYLAND_RESOURCES:
            asset = directory / name
            if not asset.is_file() or not asset.stat().st_size:
                raise ValueError(f"Missing Wayland companion resource: {asset}")
    for name in ("frames.json", "arisa.webp", "rana.webp"):
        asset = directory / "pixels" / name
        if not asset.is_file() or not asset.stat().st_size:
            raise ValueError(f"Missing pixel pet asset: {asset}")
    for name in USER_DATA:
        if (directory / name).exists():
            raise ValueError(f"User data must not be packaged: {name}")
    if any((directory / "models").iterdir()):
        raise ValueError("The packaged models directory must be empty")
    assets_library = directory / ASSET_LIBRARIES[target]
    if not assets_library.is_file() or assets_library.stat().st_size == 0:
        raise ValueError(f"Missing pet-assets library: {assets_library}")
    validate_ipc_extension(directory, target, arch)
    validate_db_extension(directory, target, arch)
    validate_audio_runtime(directory, target, arch)
    validate_config_extension(directory, target, arch)
    validate_service_extensions(directory, target, arch)
    for name in EXECUTABLES:
        path = directory / (name + (".exe" if target == "windows" else ""))
        with path.open("rb") as binary:
            header = binary.read(64)
            if target == "windows":
                if header[:2] != b"MZ":
                    raise ValueError(f"Invalid Windows executable: {path}")
                binary.seek(struct.unpack_from("<I", header, 60)[0])
                signature, machine = struct.unpack("<4sH", binary.read(6))
                expected = 0x8664 if arch == "x86_64" else 0xAA64
                if signature != b"PE\0\0" or machine != expected:
                    raise ValueError(f"Wrong executable architecture: {path}")
                if name in ("BandoriPet", "bandori-radial", "settings_process", "plugin_worker"):
                    # Subsystem is at offset 68 of the optional header, after
                    # the PE signature and the 20-byte COFF file header.
                    binary.seek(struct.unpack_from("<I", header, 60)[0] + 24 + 68)
                    subsystem = binary.read(2)
                    if name in ("settings_process", "plugin_worker"):
                        if subsystem != b"\x03\x00":
                            raise ValueError(f"Expected a Windows console component for inherited IPC: {path}")
                    elif subsystem != b"\x02\x00":
                        raise ValueError(f"Expected a Windows GUI executable: {path}")
            elif target == "linux":
                expected = 62 if arch == "x86_64" else 183
                if header[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", header, 18)[0] != expected:
                    raise ValueError(f"Wrong ELF architecture: {path}")
                if not os.access(path, os.X_OK):
                    raise ValueError(f"Missing executable permission: {path}")
            elif target == "macos" and name in NATIVE_PROGRAMS:
                # cx_Freeze launchers may still be universal at this stage.
                # Cargo builds these programs for a single explicit target.
                expected = 0x01000007 if arch == "x86_64" else 0x0100000C
                if header[:8] != struct.pack("<II", 0xFEEDFACF, expected):
                    raise ValueError(f"Wrong Mach-O architecture: {path}")
                if not os.access(path, os.X_OK):
                    raise ValueError(f"Missing executable permission: {path}")


def _check_output_path(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Invalid release destination: {path.name}")


@contextmanager
def _completed_file(destination):
    """A failed build or hash calculation must not truncate an existing artifact."""
    _check_output_path(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".bandoripet-") as temporary:
        output = Path(temporary) / destination.name
        yield output
        output.replace(destination)


def write_checksums(directory, names, filename):
    lines = []
    for name in sorted(names):
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing or empty installer: {path}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        lines.append(f"{digest.hexdigest()}  {name}\n")
    with _completed_file(directory / filename) as manifest:
        manifest.write_text("".join(lines), encoding="ascii")


def portable_zip(build, destination, *, wrapper=""):
    """Keep empty resource directories, native executable modes and the update manifest."""
    source = build.resolve(strict=True)
    if wrapper and (wrapper in (".", "..") or any(c in wrapper for c in ("/", "\\", ":"))):
        raise ValueError("A portable ZIP wrapper must be a single directory name")
    if destination.resolve().is_relative_to(source):
        raise ValueError("A release ZIP cannot be written inside its source")
    with _completed_file(destination) as output, zipfile.ZipFile(
        output, "w", zipfile.ZIP_DEFLATED, compresslevel=9,
    ) as archive:
        for path in sorted(build.rglob("*")):
            if not path.resolve(strict=True).is_relative_to(source):
                raise ValueError(f"Resource outside the build directory: {path.name}")
            archive.write(path, (Path(wrapper) / path.relative_to(build)).as_posix())


def package_windows(arch, output):
    machine = platform.machine().lower()
    if machine not in ({"amd64", "x86_64"} if arch == "x86_64" else {"arm64", "aarch64"}):
        raise ValueError(f"Native build required: {machine} != {arch}")
    build = ROOT / "BUILD" / f"BANDORI-PET-REV-RELEASE-WIN-{'AMD64' if arch == 'x86_64' else 'ARM64'}"
    validate_build(build, "windows", arch)
    names = installer_names("windows", arch)
    if output.resolve().is_relative_to(build.resolve()):
        raise ValueError("A release ZIP cannot be written inside its source")
    # Build tools produce their own filenames; publish a consistent architecture suffix.
    msi_arch = "win64" if arch == "x86_64" else "win-arm64"
    inno_arch = "amd64" if arch == "x86_64" else "arm64"
    installers = (
        ROOT / "BUILD" / f"BandoriPet-{APP_VERSION}-{msi_arch}.msi",
        ROOT / "BUILD" / f"BandoriPet-{APP_VERSION}-win{inno_arch}-setup.exe",
    )
    for source in installers:
        if source.is_symlink() or not source.is_file() or not source.stat().st_size:
            raise ValueError(f"Missing or empty installer: {source}")
    output.mkdir(parents=True, exist_ok=True)
    for name in names:
        _check_output_path(output / name)
    # Complete all copies and compression before replacing any existing artifact.
    with TemporaryDirectory(dir=output, prefix=".bandoripet-windows-") as temporary:
        stage = Path(temporary)
        for source, name in zip(installers, names[1:], strict=True):
            shutil.copy2(source, stage / name)
        portable_zip(build, stage / names[0])
        for name in names:
            (stage / name).replace(output / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("version", "validate-build", "windows", "checksums", "collect"))
    parser.add_argument("--target", choices=TARGETS)
    parser.add_argument("--arch", choices=ARCHES)
    parser.add_argument("--directory", type=Path, default=ROOT / "BUILD" / "release")
    args = parser.parse_args()
    validate_version(tag=os.environ.get("RELEASE_TAG") or None)
    if args.command == "version":
        print(APP_VERSION)
        return
    if args.command == "collect":
        names = [name for target in TARGETS for arch in ARCHES for name in installer_names(target, arch)]
        write_checksums(args.directory, names, "SHA256SUMS.txt")
        print(f"Verified {len(names)} installers for {APP_VERSION}")
        return
    if args.target is None or args.arch is None:
        parser.error("--target and --arch are required for this command")
    if args.command == "validate-build":
        validate_build(args.directory, args.target, args.arch)
        return
    if args.command == "windows":
        if args.target != "windows":
            parser.error("windows requires --target windows")
        package_windows(args.arch, args.directory)
    write_checksums(
        args.directory, installer_names(args.target, args.arch),
        f"SHA256SUMS-{args.target}-{args.arch}.txt",
    )


if __name__ == "__main__":
    main()
