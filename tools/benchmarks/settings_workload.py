"""Measure isolated Qt settings construction and resource ownership.

Run this file against each checkout after rebuilding its native extensions, e.g.
python tools/benchmarks/settings_workload.py --root ../baseline --runs 7
The offscreen test uses synthetic models and local responses only.
"""

import argparse
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from unittest.mock import patch


def measure(scratch: Path, runs: int, wizard: bool) -> dict:
    start = time.perf_counter()
    from settings_window.settings_window import SettingsWindow
    import_ms = (time.perf_counter() - start) * 1000

    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from bandori_core.config_manager import ConfigManager
    from bandori_models.model_manager import ModelManager
    from settings_window.workers import FetchModelsWorker, ModelDetailMetadataWorker

    app = QApplication.instance() or QApplication([])
    config = ConfigManager(scratch / "settings.json")
    manager = ModelManager(discover_models=False)
    path = scratch / "model.json"
    path.write_text('{"motions":{"tap":[],"idle":[]},"expressions":[{"name":"smile"}]}', encoding="utf-8")
    models = [
        dict(character=f"model{i}", costume="default", format="moc", path=str(path))
        for i in range(10)
    ]
    for item in models:
        key = item["character"]
        manager._model_paths[key, "default"] = str(path)
        manager._characters[key] = {"display": key, "costumes": [{"id": "default", "format": "moc"}]}
    config.set("models", models)

    def flush():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    class Panel(SettingsWindow):
        refreshes = 0

        def _refresh_model_list(self):
            self.refreshes += 1
            super()._refresh_model_list()

        def _nested_models_entries(self):
            return []

    with (
        patch("settings_window.settings_window.is_startup_supported", return_value=False),
        patch("settings_window.settings_window.ModelManager", return_value=manager) as rescans,
        patch("bandori_models.model_manager.model_search_dirs", return_value=[]),
    ):
        samples, ai_steps = [], []
        for index in range(runs + 1):
            rescans.reset_mock()
            start = time.perf_counter()
            panel = Panel(manager, config_manager=config, show_launch=False, first_run_wizard=wizard)
            samples.append(round((time.perf_counter() - start) * 1000, 3))
            if wizard:
                start = time.perf_counter()
                panel._wizard_go_to_step(2)
                ai_steps.append(round((time.perf_counter() - start) * 1000, 3))
            if index < runs:
                panel.close()
                panel.deleteLater()
                flush()

        result = {
            "import_ms": round(import_ms, 3),
            "wizard": wizard,
            "construction_ms": samples[1:],  # Leave the cold construction out.
            "median_ms": statistics.median(samples[1:]),
            "list_refreshes": panel.refreshes,
            "manager_rebuilds": rescans.call_count,
            "model_count": len(panel._configured_models),
        }
        try:
            if wizard:
                result["first_ai_step_ms"] = ai_steps[1:]
                result["through_ai_step_ms"] = [round(a + b, 3) for a, b in zip(samples[1:], ai_steps[1:])]
                return result
            panel.show()
            panel._on_nav_selected("llm")
            result["metadata_pending_after_navigation"] = panel._model_detail_metadata_timer.isActive()
            panel._llm_api_url.setText("https://test.invalid/v1")
            panel._llm_api_key.setText("fixture")
            with patch("settings_window.workers.native.request_json", return_value={"data": []}):
                for _ in range(20):
                    panel._fetch_models()
                    if not panel._fetch_worker.wait(3000):
                        raise TimeoutError("model-list worker did not stop")
                    flush()
            result["workers_retained_after_20_fetches"] = len(panel.findChildren(FetchModelsWorker))
            with patch.object(panel, "_update_current_llm_api_profile_label",
                              wraps=panel._update_current_llm_api_profile_label) as updates:
                panel._load_llm_config()
                result["profile_label_refreshes"] = updates.call_count
            with patch.object(manager, "_native_metadata", wraps=manager._native_metadata) as requests:
                for model in models:
                    ModelDetailMetadataWorker(manager, model).run()
                result["metadata_requests_for_10_models"] = requests.call_count
            return result
        finally:
            panel.close()
            panel.deleteLater()
            flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--wizard", action="store_true")
    parser.add_argument("--profile", choices=("debug", "release"), default="debug",
                        help="select the checkout's pet-assets library explicitly")
    args = parser.parse_args()
    if args.runs < 1 or not (args.root / "settings_window/settings_window.py").is_file():
        parser.error("use a positive run count and a project checkout")
    root = args.root.resolve()
    sys.path.insert(0, str(root))
    library = {"win32": "pet_assets.dll", "darwin": "libpet_assets.dylib"}.get(sys.platform, "libpet_assets.so")
    assets = root / "native/pet_backend/target" / args.profile / library
    if not assets.is_file():
        parser.error(f"build pet-assets for this profile first: {assets}")
    os.environ["BANDORI_PET_ASSETS"] = str(assets)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(variable, "1")
    with tempfile.TemporaryDirectory() as directory, redirect_stdout(sys.stderr):
        result = measure(Path(directory), args.runs, args.wizard)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
