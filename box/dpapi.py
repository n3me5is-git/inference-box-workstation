import base64
import os


def available():
    return os.name == "nt"


def protect(secret, description, *, machine=False):
    if not available():
        raise ValueError("DPAPI requires Windows")
    import pywintypes
    import win32crypt

    try:
        # Machine scope is reserved for the private service directory with an explicit Windows ACL.
        flags = 1 | (4 if machine else 0)
        encrypted = win32crypt.CryptProtectData(secret.encode("utf-8"), description, None, None, None, flags)
    except pywintypes.error as exc:
        raise ValueError("Windows could not protect the token for this account") from exc
    return base64.b64encode(encrypted).decode("ascii")


def unprotect(secret):
    if not available():
        raise ValueError("DPAPI requires Windows")
    import pywintypes
    import win32crypt

    try:
        encrypted = base64.b64decode(secret, validate=True)
        return win32crypt.CryptUnprotectData(encrypted, None, None, None, 1)[1].decode("utf-8")
    except (ValueError, OSError, pywintypes.error) as exc:
        raise ValueError("The saved token could not be opened by this Windows account") from exc
