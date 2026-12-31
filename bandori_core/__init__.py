"""Python adapters for settings, workers, and development tools."""
import sys


def _development_extensions():
    if getattr(sys, "frozen", False):
        return
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    base = root / ".runtime" / "python-extensions"
    if not (base.is_dir() and (root / "native/pet_backend/Cargo.toml").is_file()):
        return
    import sysconfig

    tag = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    directory = base / tag / "bandori_core"
    # Only the dedicated native build directory may precede local extensions.
    # Do not let a symlink, copied source tree or Python path shadow the package.
    if not directory.is_dir() or directory.resolve() != directory:
        return
    if all(p.is_file() and not p.is_symlink() and p.name.startswith("_pet_")
           and p.suffix in {".so", ".pyd"} for p in directory.iterdir()):
        __path__.insert(0, str(directory))


_development_extensions()
del _development_extensions
