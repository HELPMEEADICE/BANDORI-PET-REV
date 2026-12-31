from pathlib import Path
import subprocess
import sys

import psutil

from tests.native_runtime import running


def _source(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def test_config_loading_does_not_import_vision_or_outfit_workers():
    source = _source("bandori_core/config_manager.py")
    eager_imports = source.split("BASE_DIR = app_data_dir()", 1)[0]
    assert "from bandori_platform.screen_awareness import" not in eager_imports
    assert "from bandori_models.outfit_description import" not in eager_imports


def test_visible_process_starts_before_background_services():
    source = _source("native/pet_backend/crates/bandori-host/src/runtime.rs")
    startup = source.split("    fn start(&mut self)", 1)[1].split("    pub fn stop", 1)[0]
    assert ".scan(" not in startup
    assert startup.index("self.replace(selected)") < startup.index("self.start_plugins()")
    assert startup.index("self.replace(selected)") < startup.index("self.start_services()")


def test_pet_process_defers_mcp_network_import_until_shutdown(tmp_path):
    with running(tmp_path) as h:
        pid = h.pet()
        assert not psutil.Process(pid).children()
        assert not any(flag.startswith("--mcp") for flag in h.start(pid)["args"])
        assert "mcp_bridge" not in _source("native/pet_backend/src/main.rs")
        assert "mcp_bridge" not in _source("main.py")


def test_non_fluent_processes_skip_the_fluent_theme_graph():
    for path in ("main.py", "native/pet_backend/crates/bandori-host/src/main.rs", "native/pet_backend/src/main.rs"):
        source = _source(path)
        assert "app_theme" not in source and "qfluentwidgets" not in source and "PySide6" not in source


def test_controller_passes_the_known_model_format_to_pet_processes(tmp_path):
    with running(tmp_path) as h:
        args = h.start(h.pet())["args"]
        assert "--model-path" in args
        path = Path(args[args.index("--model-path") + 1])
        assert path.is_file() and path.name.endswith(".model3.json")
        assert path.parent.name == "live_default"
        assert not any(arg.endswith(".py") for arg in args)


def test_controller_limits_duplicated_qt_pixmap_cache(tmp_path):
    with running(tmp_path) as h:
        h.pet()
        processes = [psutil.Process(h.proc.pid), *h.children.values()]
        assert len(processes) == 2
        for process in processes:
            modules = {Path(item.path).name.lower() for item in process.memory_maps()}
            assert not any(name.startswith(("qt5", "qt6", "python", "libqt", "libpython", "pyside")) for name in modules)


def test_settings_owner_defers_the_import_package_backend(tmp_path):
    root = str(Path(__file__).resolve().parents[1])
    subprocess.run([
        sys.executable, "-I", "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from bandori_core.runtime_client import RuntimeClient; "
        "assert 'bandori_core.data_package' not in sys.modules; "
        "assert 'bandori_core._pet_update' not in sys.modules",
        root,
    ], cwd=tmp_path, check=True, timeout=30)
