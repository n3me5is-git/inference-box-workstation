import os
import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows shortcut integration")


def test_configuration_poll_finishes_when_the_windows_process_exits():
    import win32api
    import win32con

    from box import windows_boot

    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as child:
        handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, child.pid)
        try:
            assert not windows_boot.configuration_completed(handle)
            child.stdin.close()
            assert child.wait(10) == 0
            assert windows_boot.configuration_completed(handle)
        finally:
            handle.Close()


def test_exit_stops_background_server_and_keeps_startup_settings(tmp_path, monkeypatch):
    from box import tray

    calls = []
    window = tray.Desktop.__new__(tray.Desktop)
    window.config = SimpleNamespace(base=tmp_path)
    window.launch_at_boot = window.launch_at_logon = True
    window.boot_setup = window.process = window.boot_start_deadline = None
    window.stopping = window.quitting = False
    window.root = SimpleNamespace(after=lambda _delay, fn: fn())
    window.status = SimpleNamespace(set=lambda _status: None)
    window.icon = SimpleNamespace(title="")
    window.close = lambda: calls.append("close")
    monkeypatch.setattr(tray.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))
    monkeypatch.setattr(tray.windows_boot, "stop", lambda base: calls.append(("stop", base)))

    window.quit()
    assert calls == [("stop", tmp_path), "close"]
    assert window.launch_at_boot and window.launch_at_logon


def test_stopping_service_preserves_registration_until_removed(monkeypatch):
    from box import windows_service as ws

    @contextmanager
    def service_handle(_name, _access):
        yield "service"

    calls = []
    monkeypatch.setattr(ws, "open_service", service_handle)
    monkeypatch.setattr(ws, "stop_service", lambda service: calls.append(("stop", service)))
    monkeypatch.setattr(ws.scm, "DeleteService", lambda service: calls.append(("delete", service)))

    assert ws.request_stop("test")
    assert calls == [("stop", "service")]
    ws.remove("test")
    assert calls == [("stop", "service"), ("stop", "service"), ("delete", "service")]


def test_logon_shortcut_launches_the_tray_with_the_current_home(tmp_path, monkeypatch):
    from win32com.client import Dispatch

    from box import windows_startup

    path = tmp_path / "Inference Box (tray).lnk"
    monkeypatch.setattr(windows_startup, "startup_shortcut", lambda: path)
    home = tmp_path / "Inference Box Home"
    home.mkdir()
    command = [sys.executable, "-m", "box", "--start-minimized", "--home", str(home)]
    assert not windows_startup.enabled()

    windows_startup.set_enabled(True, command, home)
    shortcut = Dispatch("WScript.Shell").CreateShortcut(str(path))
    assert windows_startup.enabled()
    assert os.path.normcase(shortcut.TargetPath) == os.path.normcase(sys.executable)
    assert shortcut.Arguments == f'-m box --start-minimized --home "{home}"'
    assert shortcut.WorkingDirectory == str(home)

    windows_startup.set_enabled(False, command, home)
    windows_startup.set_enabled(False, command, home)
    assert not windows_startup.enabled()


def test_boot_stop_event_is_scoped_to_the_installation(tmp_path):
    import win32event

    from box import windows_boot

    other = tmp_path / "other-installation"
    assert not windows_boot.running(tmp_path)
    with windows_boot.stop_event(tmp_path) as event:
        assert windows_boot.running(tmp_path)
        assert not windows_boot.running(other)
        windows_boot.signal_stop(other)
        assert win32event.WaitForSingleObject(event, 0) == win32event.WAIT_TIMEOUT
        windows_boot.signal_stop(tmp_path)
        assert win32event.WaitForSingleObject(event, 0) == win32event.WAIT_OBJECT_0
    assert not windows_boot.running(tmp_path)


def test_service_credentials_keep_key_and_tunnel(tmp_path):
    from box import dpapi, windows_boot, windows_service
    from box.config import Configuration, atomic_json
    from box.tunnel_credentials import TunnelCredentials

    state = tmp_path / "state"
    atomic_json(state / "credentials.json", {"keys": [{"protected_token": dpapi.protect("sample", "test")}]})
    atomic_json(state / "tunnel.json", {"token": dpapi.protect("fixture", "test"), "autostart": True})
    owner = windows_boot.user_sid()
    windows_service.prepare_secrets(state, owner, owner)
    config = Configuration(tmp_path, tmp_path, None)
    assert config.service_secrets
    assert dpapi.unprotect(config.credentials["keys"][0]["protected_token"]) == "sample"
    tunnel = TunnelCredentials(config.tunnel_credentials_path, machine=True)
    assert tunnel.token() == "fixture"
    assert tunnel.status()["autostart"]
