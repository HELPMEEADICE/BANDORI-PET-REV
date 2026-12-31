import os
import subprocess
import sys
import threading

import pytest
from tests.native_runtime import EXT, executable, running


def test_launch_exception_reaps_once_even_on_reentry(tmp_path):
    import shutil

    with running(tmp_path, missing=("settings_process",)) as host:
        pet = host.pet()
        settings = tmp_path / ("settings_process" + EXT)
        settings.write_bytes(b"cannot launch")
        host.call("runtime.subscribe", topics=["process.exited"])
        requests = [host.request("settings.open") for _ in range(2)]
        assert all("error" in host.receive(key) for key in requests)
        assert host.pet() == pet
        assert not any(c["kind"] == "settings" for c in host.status()["children"])
        assert not host.events
        shutil.copy2(executable("examples/runtime_peer"), settings)
        host.call("settings.open")
        pid = host.child("settings")
        host.call("settings.open")
        assert host.child("settings") == pid
        host.call("settings.close")
        host.until(lambda _: host.events)
        assert [event["data"]["pid"] for event in host.events] == [pid]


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
