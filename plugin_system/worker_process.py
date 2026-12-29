"""Process and activation deadline owned by one managed plugin generation."""
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer
from PySide6.QtNetwork import QLocalServer

from bandori_core.process_utils import app_base_dir, process_program_and_args

from .models import PluginManifest
from .wasm_worker import worker_path


class PluginWorkerProcess(QProcess):
    def __init__(
        self,
        parent: QObject,
        root: Path,
        manifest: PluginManifest,
        server: QLocalServer,
        token: str,
    ) -> None:
        base = app_base_dir()
        if manifest.language == "wasm":
            program = str(worker_path())
            arguments = ["--run", str(root), manifest.entrypoints["worker"], manifest.id]
            server_name = server.fullServerName()
            working_directory = base
        else:
            program, arguments = process_program_and_args(str(base), "plugin_worker.py", [
                "--plugin-id", manifest.id,
                "--plugin-root", str(root),
            ])
            server_name = server.serverName()
            working_directory = root
        super().__init__(parent)
        self.plugin_id = manifest.id
        self.startup_timer = QTimer(self)
        self.startup_timer.setSingleShot(True)
        self.setProgram(program)
        self.setArguments(arguments)
        self.setWorkingDirectory(str(working_directory))
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("BANDORI_PLUGIN_RPC_NAME", server_name)
        environment.insert("BANDORI_PLUGIN_RPC_TOKEN", token)
        environment.remove("BANDORI_PLUGIN_COMPONENT_TOKEN")
        self.setProcessEnvironment(environment)
        # RPC uses a local socket. Only stderr is consumed by the host, so
        # never let Qt accumulate a worker's unbounded stdout in host memory.
        self.setStandardOutputFile(QProcess.nullDevice())


def reap_worker(process: QProcess) -> None:
    # Let shutdown finish before forcing the worker down. Windows virtualenv
    # launchers otherwise risk leaving a child holding the plugin directory.
    if process.state() != QProcess.ProcessState.NotRunning and not process.waitForFinished(1000):
        process.terminate()
        if not process.waitForFinished(1000):
            process.kill()
            process.waitForFinished(1000)
