"""Run the gateway as the same Windows user before an interactive sign-in."""

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256

import pywintypes
import win32api
import win32con
import win32cred
import win32event
import win32security
from win32com.client import Dispatch
from win32com.shell import shell, shellcon


def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    return win32security.ConvertSidToStringSid(sid)


def instance_id(base):
    identity = f"{user_sid()}\n{os.path.normcase(str(base.resolve()))}"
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


def enabled(base):
    task = get_task(base)
    return task is not None and task.Enabled


def start(base):
    task = get_task(base)
    if task is None or not task.Enabled:
        raise OSError("L’attività di avvio non è abilitata.")
    task.Run("")


def task_definition(connection, command, directory, account):
    definition = connection.NewTask(0)
    definition.RegistrationInfo.Description = "Avvia l’API di Inference Box senza aprire la tray."
    definition.Principal.UserId = account
    definition.Principal.LogonType = 1  # TASK_LOGON_PASSWORD
    definition.Principal.RunLevel = 0  # TASK_RUNLEVEL_LUA
    settings = definition.Settings
    settings.AllowDemandStart = True
    settings.DisallowStartIfOnBatteries = False
    settings.StopIfGoingOnBatteries = False
    settings.ExecutionTimeLimit = "PT0S"
    settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
    settings.RestartCount = 3
    settings.RestartInterval = "PT1M"
    trigger = definition.Triggers.Create(8)  # TASK_TRIGGER_BOOT
    trigger.Delay = "PT20S"
    action = definition.Actions.Create(0)  # TASK_ACTION_EXEC
    action.Path = command[0]
    action.Arguments = subprocess.list2cmdline(command[1:])
    action.WorkingDirectory = str(directory)
    return definition


def configure(base, operation, expected_sid, command, directory):
    if user_sid() != expected_sid:
        raise OSError("Approva la richiesta UAC con lo stesso account che esegue Inference Box.")
    connection = scheduler()
    folder = connection.GetFolder("\\")
    name = task_name(base)
    if operation == "disable":
        if get_task(base) is not None:
            # The running process retains its normal shutdown path after the trigger is removed.
            folder.DeleteTask(name, 0)
        return
    account = win32api.GetUserNameEx(win32con.NameSamCompatible)
    flags = (win32cred.CREDUI_FLAGS_GENERIC_CREDENTIALS | win32cred.CREDUI_FLAGS_DO_NOT_PERSIST |
             win32cred.CREDUI_FLAGS_KEEP_USERNAME | win32cred.CREDUI_FLAGS_ALWAYS_SHOW_UI)
    _, password, _ = win32cred.CredUIPromptForCredentials(
        "Inference Box", UserName=account, Save=False, Flags=flags,
        UiInfo={"CaptionText": "Avvia prima dell’accesso", "MessageText":
                "Immetti la password dell’account Windows per l’attività di avvio. Il PIN di Windows Hello non è valido."},
    )
    try:
        if not password:
            raise OSError("Questo tipo di attività richiede una password Windows.")
        definition = task_definition(connection, command, directory, account)
        folder.RegisterTaskDefinition(name, definition, 6, account, password, 1, None)
    finally:
        del password


def request_configuration(launcher, arguments, directory, operation):
    launched = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb="runas", lpFile=launcher[0],
                                    lpParameters=subprocess.list2cmdline([*launcher[1:], *arguments,
                                                                          "--configure-boot", operation,
                                                                          "--boot-owner", user_sid()]),
                                    lpDirectory=str(directory), nShow=win32con.SW_HIDE)
    return launched["hProcess"]


def configuration_completed(process):
    if win32event.WaitForSingleObject(process, 0) != win32con.WAIT_OBJECT_0:
        return None
    code = win32api.GetExitCodeProcess(process)
    process.Close()
    return code


def show_configuration_error(error):
    if getattr(error, "winerror", None) == 1223:
        return
    if isinstance(error, pywintypes.com_error):
        detail = error.excepinfo[2] if error.excepinfo and error.excepinfo[2] else error.strerror
    else:
        detail = str(error)
    win32api.MessageBox(0, detail, "Inference Box · Avvio prima dell’accesso", win32con.MB_ICONERROR)


def event_name(base):
    return rf"Global\InferenceBox.Stop.{instance_id(base)}"


@contextmanager
def stop_event(base):
    security = win32security.SECURITY_ATTRIBUTES()
    security.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;GA;;;SY)(A;;GA;;;{user_sid()})", 1)
    event = win32event.CreateEvent(security, True, False, event_name(base))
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


def command():
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "box"]
