"""Run only the legacy-data copier, never the app installer or privileged launcher."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bandori_core.app_update import _MACOS_LEGACY_DATA  # noqa: E402


def exercise(shell, base, *, conflict=False, symlinks=True):
    old = base / "Old.app/Contents"
    new = base / "New.app/Contents"
    for root in (old, new):
        (root / "MacOS").mkdir(parents=True)
        (root / "Resources/models").mkdir(parents=True)
        if symlinks:
            (root / "MacOS/models").symlink_to("../Resources/models", target_is_directory=True)
    files = [
        "MacOS/config.json", "MacOS/config.json.backup", "MacOS/data.db", "MacOS/data.db-wal",
        "MacOS/data.db-shm", "MacOS/session.log", "MacOS/chat_attachments/资料.png",
        "MacOS/plugins/sample/plugin.json", "MacOS/plugin_data/sample/notes.txt",
        "MacOS/revue_starlight_models/fixture/model", "MacOS/.runtime/fixture/cache",
        "Resources/models/有 空格/model", "Resources/data.db-journal",
    ]
    for name in [*files, "MacOS/old-program", "Resources/obsolete-data"]:
        path = old / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name, encoding="utf-8")
    if conflict:
        (new / "Resources/models/collision").write_bytes(b"conflict")
    script = base / "copy.sh"
    # No setup, cleanup, elevation, process control or real update command is
    # included. Only the exact shell function used by the package is run.
    script.write_text("set -euo pipefail\n" + _MACOS_LEGACY_DATA + """
required_kb=0
stage_user_data Old.app ""
[[ "$required_kb" -gt 0 ]]
stage_user_data Old.app New.app
""", encoding="utf-8", newline="\n")
    result = subprocess.run([shell, script.name], cwd=base, capture_output=True, timeout=30)
    if (result.returncode != 0) != conflict:
        raise RuntimeError(f"Unexpected fixture result {result.returncode}: {result.stderr!r}")
    for name in files:
        if (old / name).read_text(encoding="utf-8") != name:
            raise RuntimeError("Lost data from the original bundle")
        if not conflict and (new / name).read_text(encoding="utf-8") != name:
            raise RuntimeError("The staged bundle did not preserve a legacy file")
    if conflict and (new / "Resources/models/collision").read_bytes() != b"conflict":
        raise RuntimeError("Replaced a conflicting model")
    if (new / "MacOS/old-program").exists() or (new / "Resources/obsolete-data").exists():
        raise RuntimeError("Unexpected legacy code in the staged bundle")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", default="/bin/zsh" if sys.platform == "darwin" else "bash")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="Bandori 旧版 data ") as folder:
        for conflict in (False, True):
            exercise(args.shell, Path(folder) / str(conflict), conflict=conflict, symlinks=sys.platform != "win32")
    print("OK read-only legacy bundle, staging and conflict protection")


if __name__ == "__main__":
    main()
