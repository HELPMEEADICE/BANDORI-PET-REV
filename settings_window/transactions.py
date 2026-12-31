"""Durable settings-page edits. Widgets and continuations stay on the GUI thread.

A page yields at a persistence boundary. Its success message, follow-up
request and rollback all run after the matching receipt. The same page can
be used with a synchronous in-memory adapter by tests and offline editors.
"""
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from copy import copy, deepcopy
from functools import partial, wraps
import itertools
import logging
import weakref

from PySide6.QtCore import QObject, Qt, Signal, Slot
from shiboken6 import isValid

from bandori_core.runtime_client import RuntimeErrorResponse


def _failure():
    from settings_window.constants import _tr
    return OSError(_tr("SettingsWindow.config_save_failed_content",
                        default="配置文件未写入，请检查权限或磁盘占用后重试。"))


class _Action(Future):
    """Run a settings handler until its next outstanding storage receipt."""

    def __init__(self, steps, window, name):
        super().__init__()
        self._steps = steps
        self._receiver = weakref.ref(window) if isinstance(window, QObject) else None
        self._name = name

    def resume(self, done=None):
        steps = self._steps
        if steps is None:
            return
        try:
            if done is not None and self._receiver is not None:
                window = self._receiver()
                if window is None or not isValid(window):
                    self.cancel()
            value = done
            while True:
                if self.cancelled() or (isinstance(value, Future) and value.cancelled()):
                    self._steps = None
                    self.cancel()
                    steps.close()
                    return
                if isinstance(value, Future):
                    if not value.done():
                        value.add_done_callback(self.resume)
                        return
                    error = value.exception()
                    value = steps.throw(error) if error else steps.send(value.result())
                else:
                    value = steps.send(value)
        except StopIteration as end:
            self._steps = None
            self.set_result(end.value)
        except Exception as error:
            # Pass the error to a yielding caller. Slots with no caller still
            # get a diagnostic without leaking the user's configuration.
            self._steps = None
            if done is not None:
                logging.error("Settings action %s failed (%s)", self._name, type(error).__name__)
            if not self.cancelled():
                self.set_exception(error)


def config_action(action):
    """Nested actions can yield a save. Batched form validation stays inline."""
    @wraps(action)
    def start(window, *args, **kwargs):
        result = _Action(action(window, *args, **kwargs), window, action.__name__)
        result.resume()
        return result.result() if result.done() and not result.cancelled() else result
    return start


class SavedValues(dict):
    """The owner already broadcast these changes when it committed them."""


def commit_settings(window):
    writer = getattr(window, "_config_writer", None)
    if writer is not None:
        return writer.save()
    if window._cfg.save() is False:
        raise _failure()
    return None


def saved_fields(window, keys, *, first_run_defaults=False, private=False):
    writer = getattr(window, "_config_writer", None)
    if writer is not None:
        return writer.read(keys, first_run_defaults, private=private)
    return window._cfg.saved_values(keys, first_run_defaults=first_run_defaults)


def storage_task(window, function, *args):
    """Dispatch file/SQLite work with plain data. Never pass a widget or UI method."""
    writer = getattr(window, "_config_writer", None)
    if writer is None:
        return function(*args)
    return writer.task(partial(function, *args))


class ConfigWriter(QObject):
    """Bounded private requests with GUI-only configuration ownership."""
    _arrived = Signal(object, object)
    LIMIT = 24

    def __init__(self, window, config, client):
        super().__init__(window)
        self._cfg = config
        self._client = client
        self._pending = {}
        self._ids = itertools.count()
        self._pool = None
        self._closed = False
        self._arrived.connect(self._finish, Qt.ConnectionType.QueuedConnection)

    def _reserve(self):
        if self._closed or len(self._pending) >= self.LIMIT:
            raise _failure()

    def _track(self, source, patch=None, *, storage=False):
        local = Future()
        request = next(self._ids)
        self._pending[request] = local, patch, storage
        owner_ref = weakref.ref(self)

        def notify(done):
            owner = owner_ref()
            if owner is None or not isValid(owner) or owner._closed:
                return
            try:
                owner._arrived.emit(request, done)
            except RuntimeError:
                # Qt can destroy the receiver between the validity check
                # and the signal emission. No callback may outlive the form.
                if isValid(owner):
                    raise

        source.add_done_callback(notify)
        return local

    @Slot(object, object)
    def _finish(self, request, source):
        record = self._pending.pop(request, None)
        if record is None or self._closed:
            return
        local, patch, storage = record
        if local.cancelled() or source.cancelled():
            local.cancel()
            return
        if storage:
            error = source.exception()
            if error is not None:
                local.set_exception(error)
            else:
                local.set_result(source.result())
            return
        try:
            result = source.result()
            if patch is None:
                values = result.get("values") if isinstance(result, dict) else None
                if not isinstance(values, dict):
                    raise _failure()
                if result.get("persisted"):
                    self._cfg.note_saved_file()
                local.set_result(values)
            else:
                if not isinstance(result, dict) or "revision" not in result:
                    raise _failure()
                self._cfg.acknowledge_page(patch)
                local.set_result(True)
        except CancelledError:
            local.cancel()
        except (RuntimeErrorResponse, OSError, ValueError) as error:
            logging.warning("Settings transaction failed (%s)", type(error).__name__)
            local.set_exception(_failure())

    def _local(self, function):
        if self._pool is None:
            self._pool = ThreadPoolExecutor(1, thread_name_prefix="Settings storage")
        return self._pool.submit(function)

    def task(self, function):
        self._reserve()
        return self._track(self._local(function), storage=True)

    def read(self, keys, first_run_defaults=False, *, private=False):
        self._reserve()
        keys = tuple(keys)
        if self._client is not None and not first_run_defaults and not private:
            _, source = self._client.request("settings.values", {"keys": keys}, timeout=5)
        else:
            # Export preserves the latest local credentials. They do not
            # need to cross a process boundary and are never sent to a log.
            snapshot = copy(self._cfg)
            def read_saved():
                values = snapshot.saved_values(keys, first_run_defaults=first_run_defaults)
                return {"values": values, "persisted": snapshot._observed_saved_file}

            source = self._local(read_saved)
        return self._track(source)

    def last_write(self):
        return next((future for future, patch, _ in reversed(self._pending.values()) if patch is not None), None)

    def save(self):
        queued = {}
        for _, prior, _ in self._pending.values():
            if prior is not None:
                queued.update(prior)
        patch, expected = self._cfg.page_patch(queued)
        if not patch:
            return self.last_write()
        self._reserve()
        if self._client is not None:
            try:
                _, source = self._client.request("config.patch", {"changes": patch, "expected": expected}, timeout=5)
            except (RuntimeErrorResponse, OSError, ValueError) as error:
                raise _failure() from error
        else:
            snapshot = deepcopy(self._cfg)

            def save_local():
                if not snapshot.save(patch=patch):
                    raise _failure()
                return {"revision": None}

            source = self._local(save_local)
        return self._track(source, patch)

    def close(self):
        if self._closed:
            return
        self._closed = True
        outstanding, self._pending = self._pending, {}
        for local, _, _ in outstanding.values():
            # A request may already have committed. Detach the UI only, and
            # never send or cancel a second write in an attempt to undo it.
            local.cancel()
        if self._pool is not None:
            # The executor has one thread and at most LIMIT requests. Detached
            # offline saves accepted before Close must still reach the disk.
            self._pool.shutdown(wait=False)
