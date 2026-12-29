"""Own only the current pet generation. OwnedProcesses reaps all generations."""
import json
import logging

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

from bandori_core.app_info import APP_NAME
from bandori_core.config_manager import load_configured_models
from bandori_core.native_pet import native_program_and_args


class PetProcesses:
    def __init__(self, base_dir, children, ipc, ingress, services, manager, cfg, selection):
        self.base_dir = base_dir
        self.children = children
        self.ipc = ipc
        self.ingress = ingress
        self.services = services
        self.manager = manager
        self.cfg = cfg
        self.selection = selection
        self.current = []

    def configured_models(self):
        models = load_configured_models(self.cfg, self.manager)
        char, costume = self.selection["char"], self.selection["costume"]
        if not models and char and costume:
            path = self.manager.get_model_json_path(char, costume)
            if path:
                models.append({"character": char, "costume": costume, "path": path})
        return models

    def active(self):
        return any(isValid(p) and p.state() != QProcess.ProcessState.NotRunning for p in self.current)

    def owns(self, instance):
        return bool(instance) and any(
            isValid(p) and p.property("pet_instance") == instance for p in self.current
        )

    def select(self, character, costume, *, relaunch):
        changed = (character, costume) != (self.selection["char"], self.selection["costume"])
        self.selection.update(char=character, costume=costume)
        return relaunch or (changed and self.active())

    def replace(self, models):
        if self.children.shutting_down:
            return
        self.services.configure_models(models)
        previous, self.current = self.current, []
        generation = self.current
        try:
            for p in previous:
                if isValid(p) and (instance := p.property("pet_instance")) and self.ipc.router:
                    try:
                        self.ipc.router.publish("NATIVE_CONTROL\t" + json.dumps({
                            "character": p.property("pet_character"),
                            "instance": instance, "command": "shutdown",
                        }))
                    except RuntimeError:
                        logging.exception("Failed to notify retiring pet %s", instance)
                    self.ipc.router.retire_pet(instance, replacing=True)
            for index, model in enumerate(models):
                # A modal launch error can reenter settings and replace this generation.
                if self.children.shutting_down or generation is not self.current:
                    break
                try:
                    self._launch(model, index)
                except OSError as exc:
                    QMessageBox.critical(None, APP_NAME, str(exc))
        finally:
            for process in previous:
                self.children.retire(process)

    def _launch(self, model, index):
        character, costume = model["character"], model["costume"]
        program, arguments = native_program_and_args(
            self.base_dir, character, costume, model["path"], index=index,
        )
        process = QProcess(self.children)
        process.setProgram(program)
        process.setArguments(arguments)
        process.setWorkingDirectory(self.base_dir)
        process.setProperty("pet_character", character)

        def started():
            instance = f"native-pet-{process.processId()}"
            process.setProperty("pet_instance", instance)
            if self.ipc.router:
                self.ipc.router.own_pet(instance, character, costume)
                if process not in self.current:
                    self.ipc.router.retire_pet(instance, replacing=True)

        process.started.connect(started)
        self.current.append(process)
        self.children.start(process, self._finished)

    def _finished(self, process):
        generation = self.current
        try:
            if process in generation:
                # Accept final reliable placement only from the current process.
                self.ipc.sync()
                self.ingress.poll()
        finally:
            if process in generation:
                generation.remove(process)
            instance = process.property("pet_instance")
            if instance and self.ipc.router:
                self.ipc.router.retire_pet(instance)
