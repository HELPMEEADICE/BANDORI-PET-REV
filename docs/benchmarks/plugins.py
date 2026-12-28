"""Run from the checkout after building the release extension. All writes are temporary."""
from __future__ import annotations

import io
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import timeit
import zipfile
from pathlib import Path

import psutil
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
BASE = "1cf83124a5d774644735c4bedd5203a01fc59fa5"
SAMPLE = ROOT / "examples/plugins/python_managed"


def measure(fn, n=1, repeats=5):
    fn()
    return round(statistics.median(timeit.repeat(fn, number=n, repeat=repeats)) * 1e6 / n, 3)


def run(implementation, tmp):
    sys.path.insert(0, str(ROOT))
    if implementation == "python":
        archive = subprocess.check_output(["git", "archive", "--format=zip", BASE, "plugin_system"], cwd=ROOT)
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            z.extractall(tmp)
        sys.path.insert(0, str(tmp))
    from plugin_system import PluginManifest, PluginInstaller, plugin_paths, registry, scanner, signing

    grants = {"config": {"read": True}, "events": {"observe": ["chat.*"]}}
    raw = {"schema_version": 1, "id": "com.example.demo", "name": "Demo", "version": "1.0.0",
           "api": ">=1,<2", "app": ">=1", "language": "python", "entrypoints": {"worker": "main.py"},
           "permissions": grants}
    payload = json.dumps(raw).encode()
    rows = {"permission": measure(lambda: registry.permission_allowed(grants, "config.read"), 30000),
            "manifest": measure(lambda: PluginManifest.from_bytes(payload), 1000)}
    files = {name: (SAMPLE / name).read_bytes() for name in ("main.py", "plugin.json")}
    root = tmp / "scan"
    root.mkdir()
    bus = registry.PluginEventBus()

    def scan():
        for folder in sorted(root.iterdir()):
            manifest = PluginManifest.from_bytes((folder / "plugin.json").read_bytes())
            assert not scanner.scan_plugin_directory(folder, manifest, package_sha256="").blocked

    for count in (10, 100, 1000):
        for i in range(count):
            pid = f"bench.plugin.{i}"
            bus.subscribe(pid, "watch", "chat.tick", i % 11, lambda _: None)
            folder = root / str(i)
            folder.mkdir(exist_ok=True)
            (folder / "plugin.json").write_bytes(json.dumps({**json.loads(files["plugin.json"]), "id": pid}).encode())
            (folder / "main.py").write_bytes(files["main.py"])
        rows[f"route_{count}"] = measure(lambda: bus.subscriptions("chat.tick"), 10000 // count)
        rows[f"scan_{count}"] = measure(scan, repeats=3)
        if implementation == "pyo3":
            rows[f"discover_{count}"] = measure(lambda: scanner.scan_plugins(root), repeats=3)

    source = tmp / "test.zip"
    with zipfile.ZipFile(source, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    signing_key = Ed25519PrivateKey.from_private_bytes(bytes(32))
    doc = signing.build_signed_files_document(files, publisher="Example Publisher")
    signed = io.BytesIO(source.read_bytes())
    with zipfile.ZipFile(signed, "a") as z:
        z.writestr("META-INF/files.json", doc)
        z.writestr("META-INF/public_key.ed25519", signing_key.public_key().public_bytes_raw())
        z.writestr("META-INF/signature.ed25519", signing_key.sign(doc))

    def verify():
        with zipfile.ZipFile(signed) as archive:
            assert signing.verify_archive_signature(archive).valid

    rows["verify"] = measure(verify, 50)
    for commit in (False, True):
        times = []
        for i in range(16):
            installer = PluginInstaller(plugin_paths(tmp / f"home-{commit}-{i}"))
            start = timeit.default_timer()
            preview = installer.stage_local(source)
            if commit:
                installer.commit(preview)
            times.append(timeit.default_timer() - start)
            installer.cancel(preview)
        rows["install" if commit else "stage"] = round(statistics.median(times[1:]) * 1e6, 3)
    rows["peak_working_set_bytes"] = getattr(psutil.Process().memory_info(), "peak_wset", None)
    return rows


if __name__ == "__main__":
    if len(sys.argv) > 1:
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(run(sys.argv[1], Path(tmp))))
    else:
        results = {"baseline": BASE, "python_version": platform.python_version(), "os": platform.platform(),
                   "unit": "median microseconds except memory"}
        for mode in ("python", "pyo3"):
            results[mode] = json.loads(subprocess.check_output([sys.executable, __file__, mode]))
        print(json.dumps(results, indent=2))
