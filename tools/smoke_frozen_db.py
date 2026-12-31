"""Run the frozen helper's isolated native database self-test."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def smoke(directory, verify_missing=False):
    helper = Path(directory).resolve() / ("bandori-ai-event.exe" if os.name == "nt" else "bandori-ai-event")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    def run(program):
        return subprocess.run([str(program), "--database-self-test"], cwd=program.parent, env=env,
                              capture_output=True, timeout=30,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    result = run(helper)
    if result.returncode or b"Frozen database smoke passed: rust-pet-db" not in result.stdout:
        raise RuntimeError(f"Frozen database failed: {result.stdout!r} {result.stderr!r}")
    print(result.stdout.decode(errors="replace").strip())
    if verify_missing:
        suffix = ".pyd" if os.name == "nt" else ".so"
        extensions = list(helper.parent.rglob("_pet_db*" + suffix))
        if len(extensions) != 1:
            raise RuntimeError(f"Expected one frozen database extension: {extensions}")
        # The Rust helper must run even in a directory containing no Python
        # components. Exercise the retained settings binding separately, in
        # fresh interpreters so a successful import cannot mask a missing one.
        with tempfile.TemporaryDirectory(prefix="bandori-db-smoke-") as tmp:
            stage = Path(tmp)
            standalone = stage / helper.name
            shutil.copy2(helper, standalone)
            result = run(standalone)
            if result.returncode or b"Frozen database smoke passed: rust-pet-db" not in result.stdout:
                raise RuntimeError(f"Native helper depends on the Python bundle: {result.stderr!r}")
            package = stage / "bandori_core"
            package.mkdir()
            (package / "__init__.py").touch()
            shutil.copy2(Path(__file__).resolve().parents[1] / "bandori_core/native_database.py", package)
            check = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from bandori_core.native_database import open_native; "
                "db = open_native('settings.db'); "
                "assert db.call('integrity_check', {}) == 'ok'; db.close()"
            )

            def probe():
                return subprocess.run(
                    [sys.executable, "-ISB", "-c", check, str(stage)], cwd=stage, env=env,
                    capture_output=True, timeout=30,
                )

            missing = probe()
            if not missing.returncode or b"Rust database extension is missing or incompatible" not in missing.stderr:
                raise RuntimeError(f"Missing settings extension failure was unclear: {missing.stderr!r}")
            shutil.copy2(extensions[0], package)
            present = probe()
            if present.returncode:
                raise RuntimeError(f"Settings database extension failed: {present.stderr!r}")
        print("Standalone helper and missing/present settings extension checks passed")


if __name__ == "__main__":
    smoke(sys.argv[1], verify_missing="--verify-missing" in sys.argv[2:])
