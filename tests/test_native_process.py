import os
import subprocess
import sys
import threading

import pytest
from PySide6.QtCore import QProcess

from bandori_core import owned_processes


@pytest.mark.parametrize("native", [True, False])
def test_launch_exception_reaps_once_even_on_reentry(monkeypatch, native):
    if native:
        pytest.importorskip("bandori_core._pet_process")
    else:
        monkeypatch.setattr(owned_processes, "Lifecycle", None)
    owner = owned_processes.OwnedProcesses()
    process = QProcess()
    receipts = []

    def fail(*args):
        raise RuntimeError("launch failed")

    def finished(p):
        receipts.append(p)
        owner.retire(p)

    monkeypatch.setattr(owner, "_launch", fail)
    with pytest.raises(RuntimeError, match="launch failed"):
        owner.start(process, finished, stderr=lambda p: None)
    assert receipts == [process]
    assert not owner._children
    if native:
        assert owner._lifecycle.register(id(process))


@pytest.mark.skipif(os.name != "nt", reason="Windows process handle")
def test_parent_handle_waits_for_child_exit_without_blocking_python():
    from bandori_core.process_utils import _install_windows_parent_handle_watch

    pytest.importorskip("bandori_core._pet_process")
    done = threading.Event()
    calls = []
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.readline()"],
                          stdin=subprocess.PIPE) as child:
        try:
            assert _install_windows_parent_handle_watch(None, child.pid, lambda: calls.append(True), done.set)
            assert not done.wait(0.05)
        finally:
            child.stdin.close()
        assert done.wait(5)
        assert calls == [True]
