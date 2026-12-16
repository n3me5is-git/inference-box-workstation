"""Passwordless Windows service registration and access to installation files."""

import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import c_int32
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32file
import win32security
import win32service as scm

from . import dpapi
from .config import PACKAGE_ROOT, atomic_json, read_json

CONTROL = scm.SERVICE_QUERY_STATUS | scm.SERVICE_START | scm.SERVICE_STOP
FILE_RX = 0x1200A9
FILE_MODIFY = 0x1301BF
INHERIT = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE


@contextmanager
def manager(access=scm.SC_MANAGER_CONNECT):
    handle = scm.OpenSCManager(None, None, access)
    try:
        yield handle
    finally:
        scm.CloseServiceHandle(handle)


@contextmanager
def open_service(name, access):
    with manager() as handle:
        try:
            service = scm.OpenService(handle, name, access)
        except pywintypes.error as exc:
            if exc.winerror != 1060:
                raise
            service = None
        try:
            yield service
        finally:
            if service is not None:
                scm.CloseServiceHandle(service)


def registered(name):
    with open_service(name, scm.SERVICE_QUERY_STATUS) as service:
        return service is not None


def start(name):
    with open_service(name, CONTROL) as service:
        if service is None:
            raise OSError("Il servizio Inference Box non è installato.")
        if scm.QueryServiceStatus(service)[1] == scm.SERVICE_STOPPED:
            scm.StartService(service, None)


def request_stop(name):
    with open_service(name, CONTROL) as service:
        if service is None:
            return False
        if scm.QueryServiceStatus(service)[1] not in {scm.SERVICE_STOPPED, scm.SERVICE_STOP_PENDING}:
            scm.ControlService(service, scm.SERVICE_CONTROL_STOP)
        return True


def remove(name):
    with open_service(name, CONTROL | win32con.DELETE) as service:
        if service is None:
            return
        status = scm.QueryServiceStatus(service)[1]
        if status != scm.SERVICE_STOPPED:
            if status != scm.SERVICE_STOP_PENDING:
                scm.ControlService(service, scm.SERVICE_CONTROL_STOP)
            for _ in range(70):
                if scm.QueryServiceStatus(service)[1] == scm.SERVICE_STOPPED:
                    break
                time.sleep(.5)
            else:
                raise OSError("Il servizio Inference Box non si è arrestato.")
        scm.DeleteService(service)


def grant_path(path, sid, rights, inherit=INHERIT):
    path = str(path.resolve(strict=True))
    kind = win32security.SE_FILE_OBJECT
    info = win32security.DACL_SECURITY_INFORMATION
    descriptor = win32security.GetNamedSecurityInfo(path, kind, info)
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:  # Existing null DACL already allows access.
        return
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        if (ace[0][0] == win32security.ACCESS_ALLOWED_ACE_TYPE and ace[0][1] == inherit
                and ace[1] & rights == rights and ace[2] == sid):
            return
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION_DS, inherit, rights, sid)
    win32security.SetNamedSecurityInfo(path, kind, info, None, None, acl, None)


def allow_installation(base, root, profile, service_sid):
    for directory in {base, root}:
        grant_path(directory, service_sid, FILE_RX, 0)
    for directory in (root / "Engines", root / "Models", Path(sys.executable).parent):
        if directory.is_dir():
            grant_path(directory, service_sid, FILE_RX)
    for directory in (root / "Models", root / "Models" / "LLM", root / "Engines"):
        if directory.is_dir():
            for child in directory.iterdir():
                if child.is_junction() or child.is_symlink():
                    grant_path(child, service_sid, FILE_RX)
    for directory in {base / "state", base / "artifacts", base / "profiles"}:
        directory.mkdir(parents=True, exist_ok=True)
        grant_path(directory, service_sid, FILE_MODIFY)
    if profile.is_file() and not profile.resolve().is_relative_to((base / "profiles").resolve()):
        grant_path(profile, service_sid, FILE_RX, 0)
    # Venvs delegate to the underlying Python installation. Grant access only to bases in use.
    engines = root / "Engines"
    if engines.is_dir():
        for config in engines.glob("*/runtime/pyvenv.cfg"):
            for line in config.read_text(encoding="utf-8-sig").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "home":
                    python_home = Path(value.strip())
                    if python_home.is_absolute() and (python_home / "python.exe").is_file():
                        grant_path(python_home, service_sid, FILE_RX)
                    break


def prepare_secrets(state, owner, service_sid):
    private = state / "service-secrets"
    # Disable inheritance here. Other local accounts must not be able to read machine-scoped DPAPI blobs.
    rights = f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{owner})(A;OICI;0x1301bf;;;{service_sid})"
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(rights, 1)
    if not private.exists():
        attributes = win32security.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = descriptor
        win32file.CreateDirectory(str(private), attributes)
    if not private.is_dir() or private.is_symlink() or private.is_junction():
        raise OSError("Directory delle credenziali del servizio non valida.")
    win32security.SetNamedSecurityInfo(str(private), win32security.SE_FILE_OBJECT,
                                       c_int32(win32security.DACL_SECURITY_INFORMATION | 0x80000000).value,
                                       None, None, descriptor.GetSecurityDescriptorDacl(), None)
    credentials = private / "credentials.json"
    if credentials.is_file():
        return
    keys = read_json(state / "credentials.json", {"keys": []})
    tunnel = read_json(state / "tunnel.json", {})
    for entry in keys["keys"]:
        if blob := entry.get("protected_token"):
            entry["protected_token"] = dpapi.protect(dpapi.unprotect(blob), "Inference Box API key", machine=True)
    if blob := tunnel.get("token"):
        tunnel["token"] = dpapi.protect(dpapi.unprotect(blob), "Inference Box Cloudflare", machine=True)
    if tunnel:
        atomic_json(private / "tunnel.json", tunnel)
    # Publish last. Until this file exists the gateway reads the original credentials.
    atomic_json(credentials, keys)


def install(name, base, root, profile, owner, stop_event, arguments):
    if registered(name):
        return
    wrapper = PACKAGE_ROOT / "service" / "InferenceBox.Service.exe"
    if not getattr(sys, "frozen", False) or not wrapper.is_file():
        raise OSError("Usa la release Windows di Inference Box per registrare il servizio.")
    service_bin = base / "service-bin"
    service_bin.mkdir(exist_ok=True)
    target = service_bin / "InferenceBox.Service.exe"
    shutil.copyfile(wrapper, target)
    command = subprocess.list2cmdline([str(target), name, sys.executable, str(base), stop_event, *arguments])
    account = "NT SERVICE\\" + name
    with manager(scm.SC_MANAGER_CREATE_SERVICE) as handle:
        service = scm.CreateService(handle, name, "Inference Box", scm.SERVICE_ALL_ACCESS,
                                    scm.SERVICE_WIN32_OWN_PROCESS, scm.SERVICE_DEMAND_START,
                                    scm.SERVICE_ERROR_NORMAL, command, None, 0, None, account, None)
        configured = False
        try:
            sid = win32security.LookupAccountName(None, account)[0]
            allow_installation(base, root, profile, sid)
            grant_path(service_bin, sid, FILE_RX)
            prepare_secrets(base / "state", owner, win32security.ConvertSidToStringSid(sid))
            permissions = win32security.DACL_SECURITY_INFORMATION
            descriptor = scm.QueryServiceObjectSecurity(service, permissions)
            acl = descriptor.GetSecurityDescriptorDacl()
            acl.AddAccessAllowedAce(win32security.ACL_REVISION, CONTROL,
                                    win32security.ConvertStringSidToSid(owner))
            descriptor.SetSecurityDescriptorDacl(True, acl, False)
            scm.SetServiceObjectSecurity(service, permissions, descriptor)
            scm.ChangeServiceConfig(service, scm.SERVICE_NO_CHANGE, scm.SERVICE_AUTO_START, scm.SERVICE_NO_CHANGE,
                                    None, None, 0, None, None, None, None)
            configured = True
        finally:
            if not configured:
                scm.DeleteService(service)
            scm.CloseServiceHandle(service)
