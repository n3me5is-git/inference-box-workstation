import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from pywintypes import com_error
from win32com.client import Dispatch
from win32com.shell import shell, shellcon


def startup_shortcut():
    folder = shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, None, 0)
    return Path(folder) / "Inference Box (tray).lnk"


def enabled():
    try:
        return startup_shortcut().is_file()
    except (OSError, com_error):
        return False


def set_enabled(value, command, working_directory):
    try:
        path = startup_shortcut()
        if not value:
            path.unlink(missing_ok=True)
            return
        with TemporaryDirectory(dir=path.parent.parent) as staging:
            pending = Path(staging) / path.name
            shortcut = Dispatch("WScript.Shell").CreateShortcut(str(pending))
            shortcut.TargetPath = command[0]
            shortcut.Arguments = subprocess.list2cmdline(command[1:])
            shortcut.WorkingDirectory = str(working_directory)
            shortcut.Description = "Inference Box"
            shortcut.Save()
            pending.replace(path)
    except com_error as error:
        raise OSError("Could not update the Windows Startup shortcut") from error
