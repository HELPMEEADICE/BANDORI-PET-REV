"""Compare a local cx_Freeze MSI with its frozen tree without installing it.

The Windows build environment needs 7-Zip for reading the embedded cabinet.
Only that cabinet is staged in a temporary directory. Payloads go to stdout
and are compared in chunks, never extracted to paths supplied by the MSI.
"""

import argparse
import importlib
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer.native_release import validate_msi  # noqa: E402


def _rows(database, query):
    view = database.OpenView(query)
    try:
        view.Execute(None)
        while record := view.Fetch():
            yield tuple(record.GetString(i) for i in range(1, record.GetFieldCount() + 1))
    finally:
        view.Close()


def _long_name(value):
    name = value.split("|")[-1]
    if name in ("", ".", "..") or PureWindowsPath(name).name != name or ":" in name:
        raise ValueError("Invalid MSI destination name")
    return name


def _destinations(database):
    directories = {key: (parent, name.split(":", 1)[0]) for key, parent, name in _rows(
        database, "SELECT Directory,Directory_Parent,DefaultDir FROM Directory"
    )}
    components = dict(_rows(database, "SELECT Component,Directory_ FROM Component"))
    files = {}
    targets = set()
    for key, component, name, size in _rows(database, "SELECT File,Component_,FileName,FileSize FROM File"):
        folder = components[component]
        path = Path(_long_name(name))
        ancestors = set()
        while folder != "TARGETDIR":
            if folder in ancestors or folder not in directories:
                raise ValueError("MSI directory outside TARGETDIR")
            ancestors.add(folder)
            folder, part = directories[folder]
            if part != ".":
                path = _long_name(part) / path
        if key in files or path.as_posix().casefold() in targets or int(size) < 0:
            raise ValueError("Invalid or duplicate MSI file")
        files[key] = path, int(size)
        targets.add(path.as_posix().casefold())
    media = list(_rows(database, "SELECT Cabinet,LastSequence FROM Media"))
    if media != [("#distfiles", str(len(files)))] or not files:
        raise ValueError("Expected one embedded distfiles cabinet")
    return files


def _compare(stream, listing, files, frozen):
    entries = re.findall(r"(?m)^Path = (.+)\nSize = (\d+)\n", listing.replace("\r", ""))
    if len(entries) != len(files) or {key for key, _ in entries} != files.keys():
        raise ValueError("The cabinet contents differ from the MSI file table")
    for key, size in entries:
        relative, remaining = files[key]
        source = frozen / relative
        if int(size) != remaining or not source.resolve(strict=True).is_relative_to(frozen):
            raise ValueError(f"Invalid cabinet destination or size: {relative}")
        with source.open("rb") as original:
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk or chunk != original.read(len(chunk)):
                    raise ValueError(f"MSI payload does not match the build: {relative}")
                remaining -= len(chunk)
            if original.read(1):
                raise ValueError(f"MSI truncated a file: {relative}")
    if stream.read(1):
        raise ValueError("Unexpected trailing cabinet data")


def verify(msi_path: Path, frozen: Path, seven_zip: str):
    msi = importlib.import_module("msilib._msi" if sys.version_info >= (3, 13) else "_msi")
    msi_path = msi_path.resolve(strict=True)
    frozen = frozen.resolve(strict=True)
    validate_msi(msi_path, msi)
    database = msi.OpenDatabase(str(msi_path), msi.MSIDBOPEN_READONLY)
    try:
        files = _destinations(database)
    finally:
        database.Close()
    expected = {p.relative_to(frozen).as_posix() for p in frozen.rglob("*") if p.is_file()}
    if expected != {p.as_posix() for p, _ in files.values()}:
        raise ValueError("MSI destinations differ from the frozen tree")
    with TemporaryDirectory(prefix="BandoriPet-MSI-") as work:
        cabinet = Path(work) / "payload.cab"
        with cabinet.open("xb") as output:
            subprocess.run([seven_zip, "x", "-so", "--", msi_path, "distfiles"], check=True, stdout=output)
        listing = subprocess.check_output([seven_zip, "l", "-slt", "-sccUTF-8", "--", cabinet], encoding="utf-8")
        with subprocess.Popen([seven_zip, "x", "-so", "--", cabinet], stdout=subprocess.PIPE) as process:
            _compare(process.stdout, listing, files, frozen)
            if process.wait():
                raise RuntimeError("7-Zip could not decode the MSI payload")
    print(f"OK MSI shortcut and {len(files)} embedded files match the frozen build")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("msi", type=Path)
    parser.add_argument("frozen", type=Path)
    parser.add_argument("--seven-zip", default=shutil.which("7z.exe"))
    args = parser.parse_args()
    if sys.platform != "win32" or not args.seven_zip:
        parser.error("A Windows build environment and 7-Zip are required")
    verify(args.msi, args.frozen, args.seven_zip)


if __name__ == "__main__":
    main()
