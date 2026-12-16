import os
import sys

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows shortcut integration")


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
