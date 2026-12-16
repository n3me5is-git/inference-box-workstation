import hashlib
import ipaddress
import secrets
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException

from . import dpapi

LAN = ipaddress.ip_network("192.168.0.0/16")


def local_host(host_header):
    try:
        host = urlsplit("//" + host_header).hostname
    except ValueError:
        return False
    if not host:
        return False
    if host.casefold() in {"localhost", socket.gethostname().casefold()}:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class Principal:
    id: str
    models: tuple[str, ...] = ("*",)
    endpoints: tuple[str, ...] = ("*",)
    model_scope: str = "profile"

    def permits(self, endpoint, model=None, *, selector=None):
        if self.model_scope == "exact" and selector is not None:
            model = selector
        return ("*" in self.endpoints or endpoint in self.endpoints) and (
            model is None or "*" in self.models or model in self.models
        )

    def require(self, endpoint, model=None, *, selector=None):
        if not self.permits(endpoint, model, selector=selector):
            raise HTTPException(403, "This API key does not allow the requested operation")


def key_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def trusted_peer(request):
    if request.client:
        try:
            address = ipaddress.ip_address(request.client.host)
            return address.is_loopback or address in LAN
        except ValueError:
            pass
    return False


def principal_for(request, config, strict=False):
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.lstrip().partition(" ")
    bearer = scheme.lower() == "bearer"
    if bearer and token:
        digest = key_digest(token)
        for entry in config.credentials["keys"]:
            if secrets.compare_digest(entry["digest"], digest):
                return Principal(entry["id"], tuple(entry["models"]), tuple(entry["endpoints"]),
                                 entry.get("model_scope", "profile"))
    settings = config.settings
    local_bearer = bearer and token.strip() in {"", "local"}
    if not strict and (not authorization or (local_bearer and settings.lan_empty_bearer)):
        peer = request.client.host if request.client else ""
        if not authorization and not settings.auth_required:
            return Principal(f"local:{peer}")
        if settings.lan_bypass and trusted_peer(request) and local_host(request.headers.get("host", "")):
            return Principal(f"local:{peer}")
    raise HTTPException(401, "Bearer token required or invalid", headers={"WWW-Authenticate": "Bearer"})


def replace_key_token(entry, *, recoverable, machine=False):
    token = "ibox_" + secrets.token_urlsafe(34)
    entry = {**entry, "digest": key_digest(token)}
    if recoverable:
        if machine:
            entry["protected_token"] = dpapi.protect(token, "Inference Box API key", machine=True)
        else:
            entry["protected_token"] = dpapi.protect(token, "Inference Box API key")
    else:
        entry.pop("protected_token", None)
    return entry, token


def issue_key(config, label, models, endpoints, model_scope="profile", *, recoverable=False):
    entry, token = replace_key_token({"id": secrets.token_hex(8), "label": label, "models": models,
                                      "endpoints": endpoints, "model_scope": model_scope},
                                     recoverable=recoverable, machine=config.service_secrets)
    config.save_credentials({**config.credentials, "keys": [*config.credentials["keys"], entry]})
    return {**public_key(entry), "token": token}


def public_key(entry):
    return {"id": entry["id"], "label": entry["label"], "models": entry["models"],
            "endpoints": entry["endpoints"], "model_scope": entry.get("model_scope", "profile"),
            "recoverable": bool(entry.get("protected_token"))}


def reveal_key(entry):
    token = dpapi.unprotect(entry["protected_token"])
    if not secrets.compare_digest(entry["digest"], key_digest(token)):
        raise ValueError("The saved token does not match this API key")
    return token
