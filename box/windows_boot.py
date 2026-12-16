"""Register and control pre-login startup from the user's desktop."""

import asyncio
import os
import subprocess
import time
import sys
from contextlib import contextmanager
from hashlib import sha256

import pywintypes
import win32api
import win32con
import win32event
import win32security
from win32com.client import Dispatch
from win32com.shell import shell, shellcon

from . import windows_service


def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    return win32security.ConvertSidToStringSid(sid)


def instance_id(base, owner=None):
    identity = f"{owner or user_sid()}\n{os.path.normcase(str(base.resolve()))}"
    return sha256(identity.encode()).hexdigest()[:20]


def task_name(base):
    return f"Inference Box - {instance_id(base)}"


def scheduler():
    connection = Dispatch("Schedule.Service")
    connection.Connect()
    return connection


def get_task(base):
    folder = scheduler().GetFolder("\\")
    try:
        return folder.GetTask(task_name(base))
    except pywintypes.com_error as exc:
        code = exc.excepinfo[-1] if exc.excepinfo else exc.hresult
        if code & 0xFFFFFFFF == 0x80070002:
            return None
        raise


def service_name(base):
    return f"InferenceBox-{instance_id(base)}"


def enabled(base):
    return windows_service.registered(service_name(base))


def start(base):
    windows_service.start(service_name(base))


def stop(base):
    if windows_service.request_stop(service_name(base)):
        return
    signal_stop(base)
    deadline = time.monotonic() + 30
    while running(base):
        if time.monotonic() >= deadline:
            raise OSError("Il server Inference Box non si è arrestato.")
        time.sleep(.25)


def configure(base, root, profile, operation, expected_sid, arguments):
    if user_sid() != expected_sid:
        raise OSError("Approva la richiesta UAC con lo stesso account che esegue Inference Box.")
    if operation == "disable":
        windows_service.remove(service_name(base))
    else:
        windows_service.install(service_name(base), base, root, profile, expected_sid, event_name(base), arguments)
    if get_task(base) is not None:
        scheduler().GetFolder("\\").DeleteTask(task_name(base), 0)


def request_configuration(launcher, arguments, directory, operation):
    launched = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb="runas", lpFile=launcher[0],
                                    lpParameters=subprocess.list2cmdline([*launcher[1:], *arguments,
                                                                          "--configure-boot", operation,
                                                                          "--boot-owner", user_sid()]),
                                    lpDirectory=str(directory), nShow=win32con.SW_HIDE)
    return launched["hProcess"]


def configuration_completed(process):
    if win32event.WaitForSingleObject(process, 0) != win32con.WAIT_OBJECT_0:
        return False
    process.Close()
    return True


def show_configuration_error(error):
    if getattr(error, "winerror", None) == 1223:
        return
    if isinstance(error, pywintypes.com_error):
        detail = error.excepinfo[2] if error.excepinfo and error.excepinfo[2] else error.strerror
    else:
        detail = str(error)
    win32api.MessageBox(0, detail, "Inference Box · Avvio prima dell’accesso", win32con.MB_ICONERROR)


def event_name(base, owner=None):
    return rf"Global\InferenceBox.Stop.{instance_id(base, owner)}"


@contextmanager
def stop_event(base, owner=None):
    security = win32security.SECURITY_ATTRIBUTES()
    accounts = {user_sid(), owner} - {None}
    allowed = "".join(f"(A;;GA;;;{sid})" for sid in sorted(accounts))
    security.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;GA;;;SY){allowed}", 1)
    event = win32event.CreateEvent(security, True, False, event_name(base, owner))
    try:
        if win32api.GetLastError() == 183:
            raise OSError("Esiste già un evento di controllo per questa installazione.")
        yield event
    finally:
        event.Close()


def background_event(base, access=win32con.SYNCHRONIZE):
    try:
        return win32event.OpenEvent(access, False, event_name(base))
    except pywintypes.error as exc:
        if exc.winerror == 2:
            return None
        raise


def running(base):
    handle = background_event(base)
    if handle is None:
        return False
    handle.Close()
    return True


def signal_stop(base):
    handle = background_event(base, win32event.EVENT_MODIFY_STATE)
    if handle is not None:
        try:
            win32event.SetEvent(handle)
        finally:
            handle.Close()


async def wait_for_stop(event, stop):
    while win32event.WaitForSingleObject(event, 0) != win32con.WAIT_OBJECT_0:
        await asyncio.sleep(.25)
    stop.set()
