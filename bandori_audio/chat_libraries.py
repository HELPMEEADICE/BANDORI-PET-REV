"""Locate the Windows audio wheels for the Rust chat process without opening a device."""
import struct
import sys
from pathlib import Path


_WINDOWS_DLLS = {
    "win-amd64": ("libsndfile_x64.dll", "libportaudio64bit.dll", 0x8664),
    "win-arm64": ("libsndfile_arm64.dll", "libportaudioarm64.dll", 0xAA64),
    "win32": ("libsndfile_x86.dll", "libportaudio32bit.dll", 0x014C),
}
_WHEELS = (
    ("BANDORI_CHAT_SNDFILE_DLL", Path("_soundfile_data")),
    ("BANDORI_CHAT_PORTAUDIO_DLL", Path("_sounddevice_data/portaudio-binaries")),
)


def _site_packages():
    import site

    # Use interpreter installation roots in import order. Never search arbitrary
    # sys.path entries, PATH, the working directory, or the pet's data folders.
    roots = {Path(p) for p in site.getsitepackages()}
    if site.ENABLE_USER_SITE:
        roots.add(Path(site.getusersitepackages()))
    for entry in sys.path:
        if not isinstance(entry, str):
            continue
        path = Path(entry)
        if path.name.lower() == "site-packages" and path.is_absolute() and path in roots:
            try:
                yield path.resolve(strict=True)
            except (OSError, RuntimeError):
                continue


def configure_chat_audio(env):
    """Only the source launcher may forward its installed wheel DLLs to a child."""
    for key, _ in _WHEELS:
        env.remove(key)
    if sys.platform != "win32" or getattr(sys, "frozen", False):
        return
    import sysconfig

    target = _WINDOWS_DLLS.get(sysconfig.get_platform())
    if not target:
        return
    *names, _machine = target
    roots = tuple(_site_packages())
    for (key, directory), name in zip(_WHEELS, names, strict=True):
        for root in roots:
            path = root / directory / name
            try:
                if path.is_file() and path.resolve(strict=True) == path:
                    env.insert(key, str(path))
                    break
            except (OSError, RuntimeError):
                continue


def validate_bundled_audio(build_dir, platform):
    """Reject incomplete or wrong-architecture Windows payloads before release."""
    *names, machine = _WINDOWS_DLLS[platform]
    root = Path(build_dir).resolve()
    for (_, directory), name in zip(_WHEELS, names, strict=True):
        path = root / "lib" / directory / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"Missing bundled chat audio DLL: {path}")
        with path.open("rb") as dll:
            header = dll.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                raise ValueError(f"Invalid chat audio DLL: {path}")
            dll.seek(struct.unpack_from("<I", header, 60)[0])
            if dll.read(6) != struct.pack("<4sH", b"PE\0\0", machine):
                raise ValueError(f"Wrong chat audio DLL architecture: {path}")
