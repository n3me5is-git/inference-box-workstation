from . import dpapi
from .config import atomic_json, read_json


def verify_token(token):
    if not isinstance(token, str) or not 1 <= len(token) <= 4000 or any(char.isspace() for char in token):
        raise ValueError("Enter a valid Cloudflare connector token")
    return token


def protect(token):
    return dpapi.protect(token, "Inference Box Cloudflare")


def unprotect(token):
    return dpapi.unprotect(token)


class TunnelCredentials:
    def __init__(self, path, *, machine=False):
        self.path = path
        self.machine = machine

    def status(self):
        entry = read_json(self.path, {})
        return {"saved_token": bool(entry.get("token")), "autostart": entry.get("autostart") is True}

    def token(self):
        encrypted = read_json(self.path, {}).get("token")
        return verify_token(unprotect(encrypted)) if encrypted else None

    def save(self, token, autostart, *, forget=False):
        if type(autostart) is not bool or type(forget) is not bool:
            raise ValueError("Invalid tunnel options")
        if forget:
            self.path.unlink(missing_ok=True)
            return
        encrypted = read_json(self.path, {}).get("token")
        if token:
            if self.machine:
                encrypted = dpapi.protect(verify_token(token), "Inference Box Cloudflare", machine=True)
            else:
                encrypted = protect(verify_token(token))
        if not encrypted and autostart:
            raise ValueError("Save a connector token before enabling automatic start")
        if encrypted:
            atomic_json(self.path, {"token": encrypted, "autostart": autostart})
