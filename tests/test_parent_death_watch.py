from pathlib import Path


def test_parent_death_watch_uses_windows_process_handle():
    source = Path("bandori_core/process_utils.py").read_text(encoding="utf-8")

    assert "def _install_windows_parent_handle_watch" in source
    assert 'if os.name == "nt":' in source
    assert "on_parent_death" in source
    assert "from bandori_core._pet_process import ParentHandle" in source
    assert "handle = ParentHandle(parent_pid)" in source
    native = Path("native/pet_backend/crates/pet-process/src/lib.rs").read_text(encoding="utf-8")
    assert "OpenProcess(PROCESS_SYNCHRONIZE" in native
    assert "WaitForSingleObject(handle.as_raw_handle(), INFINITE)" in native
    assert "BandoriPetParentDeathWatch" in source


def test_native_pet_watches_parent_and_restarts_main_only_for_primary_role():
    # The companion process test in test_native_backend.py exercises the
    # process exiting with 259 while another handle keeps its PID reserved.
    source = Path("native/pet_backend/src/main.rs").read_text(encoding="utf-8")
    owner = Path("native/pet_backend/src/owner.rs").read_text(encoding="utf-8")
    assert "owner::Owner::watch(args.parent)" in source
    assert "owner::Owner::exited" in source
    assert "index == 0 && (!recovered || uptime >= RESTART_COOLDOWN)" in owner
    assert 'env_remove("BANDORI_PET_IPC_SERVER_NAME")' in owner
    assert "pet_process::windows::open(pid)" in owner
    assert "WaitForSingleObject(HANDLE(self.process.as_raw_handle()), 0)" in owner
    assert "GetExitCodeProcess(" not in owner


def test_native_shutdown_runs_before_parent_death_relaunch():
    source = Path("native/pet_backend/src/main.rs").read_text(encoding="utf-8")
    shutdown = source.index("if self.shutdown")
    parent = source.index("owner::Owner::exited")
    restart = source.index("owner::recover(")
    assert shutdown < parent < restart
    assert "self.stop(event_loop);" in source[shutdown:parent]
    assert '"SHUTDOWN" => self.shutdown = true' in source


def test_windows_tray_icon_gets_periodic_reshow_timer():
    source = Path("native/pet_backend/crates/pet-platform/src/win_tray.rs").read_text(encoding="utf-8")
    assert "SetTimer(hwnd, CHECK_TRAY, VISIBILITY_MS, None)" in source
    assert "VISIBILITY_MS: u32 = 5000" in source
    assert "WM_TIMER if msg.hwnd == state.hwnd && msg.wParam == CHECK_TRAY" in source
    assert "state.check_visibility()" in source and "TASKBAR => state.install()" in source
    assert "KillTimer(self.hwnd, CHECK_TRAY)" in source
