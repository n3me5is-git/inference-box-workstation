import asyncio
import hashlib
import ipaddress
import json
import re
import secrets

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import ValidationError

from . import dpapi, expert_profiles, prisma
from .api import CHAT, ENDPOINTS, json_object, limited_body
from .addresses import LAN, listener_addresses
from .config import PACKAGE_ROOT
from .security import Principal, issue_key, local_host, public_key, replace_key_token, reveal_key
from playground.launcher import AUDIO_UPLOAD_ROUTES, FFMPEG_ASSET, FFMPEG_CHUNK, allows

PUBLIC = PACKAGE_ROOT / "ui"
PLAYGROUND_UI = PACKAGE_ROOT / "playground"
LABEL_LIMIT = 80

class PlaygroundAsset(Response):
    def __init__(self, app, path):
        super().__init__()
        self.app = app
        self.path = path

    async def __call__(self, scope, receive, send):
        # The admin request already passed authentication. Forward its stream without
        # materializing the video in an in-process HTTP client's response buffer.
        downstream = {**scope, "method": "GET", "path": self.path, "raw_path": self.path.encode(),
                      "headers": [(b"host", b"127.0.0.1")]}
        await self.app(downstream, receive, send)


def admin_app(runtime):
    app = FastAPI(title="Inference Box settings", docs_url=None, redoc_url=None, openapi_url=None)
    auth = HTTPBasic(auto_error=False)
    config = runtime.config

    def peer_address(request):
        try:
            return ipaddress.ip_address(request.client.host) if request.client else None
        except ValueError:
            return None

    def is_local(request):
        return bool((address := peer_address(request)) and address.is_loopback)

    def key_recovery_available():
        return bool(config.credentials.get("password")) and dpapi.available()

    def require_key_recovery():
        if not key_recovery_available():
            raise HTTPException(403, "Il recupero richiede una password amministratore personale e Windows DPAPI.")

    async def login(request: Request, credentials: HTTPBasicCredentials | None = Depends(auth)):
        address = peer_address(request)
        if address is None or (not address.is_loopback and (
                config.startup.admin_host != "0.0.0.0" or not any(address in network for network in LAN))):
            raise HTTPException(403, "The settings console is available only on this PC and the enabled LAN")
        if not local_host(request.headers.get("host", "")):
            raise HTTPException(403, "Use the local host name or IP address for settings")
        if not config.credentials.get("password") and not address.is_loopback:
            raise HTTPException(403, "Set a new password from the local console before using LAN settings")
        if (not credentials or len(credentials.password) > 1024 or
                not await asyncio.to_thread(config.check_admin, credentials.username, credentials.password)):
            raise HTTPException(401, "Administrator credentials required",
                                headers={"WWW-Authenticate": 'Basic realm="Inference Box"'})
        if request.method in {"POST", "PUT", "DELETE"} and request.headers.get("x-inference-box") != "settings":
            raise HTTPException(403, "Settings request header required")

    @app.middleware("http")
    async def secure_headers(request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; "
                                    "media-src blob:; frame-ancestors 'none'; base-uri 'none'")
        return response

    prisma.install(app, runtime.api, login)

    @app.get("/", dependencies=[Depends(login)])
    async def index():
        return FileResponse(PUBLIC / "index.html")

    @app.get("/assets/{name}", dependencies=[Depends(login)])
    async def ui_file(name: str):
        if name not in {"settings.css", "settings.js", "activity.js"}:
            raise HTTPException(404)
        return FileResponse(PUBLIC / name)

    @app.get("/playground", dependencies=[Depends(login)])
    async def workbench():
        return FileResponse(PLAYGROUND_UI / "index.html")

    @app.get("/markdown-it.js", dependencies=[Depends(login)])
    @app.get("/markdown-it.LICENSE.txt", dependencies=[Depends(login)])
    @app.get("/playground.js", dependencies=[Depends(login)])
    @app.get("/playground.css", dependencies=[Depends(login)])
    @app.get("/help.js", dependencies=[Depends(login)])
    @app.get("/help.css", dependencies=[Depends(login)])
    @app.get("/media-controls.js", dependencies=[Depends(login)])
    async def workbench_file(request: Request):
        return FileResponse(PLAYGROUND_UI / request.url.path[1:])

    @app.post("/playground/bridge/{path:path}", dependencies=[Depends(login)])
    async def workbench_api(path: str, request: Request):
        route = "/" + path
        if request.url.query:
            route += "?" + request.url.query
        method = request.headers.get("x-playground-method")
        if not allows(route, method):
            raise HTTPException(405, "This operation is unavailable in the Playground")

        async def admin_api(scope, receive, send):
            scope["inference_box_admin"] = Principal("admin")
            await runtime.api.app(scope, receive, send)

        if FFMPEG_ASSET.fullmatch(route):
            return PlaygroundAsset(admin_api, route)
        limit = 8_000_000 if FFMPEG_CHUNK.fullmatch(route) else config.settings.request_limit_mib * 2**20
        body = request.stream() if route in AUDIO_UPLOAD_ROUTES else await limited_body(request, limit)

        headers = {}
        for name in ("Content-Type", "X-Inference-Request-ID"):
            if value := request.headers.get(name):
                headers[name] = value
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_api), base_url="http://127.0.0.1") as client:
            result = await client.request(method, route, headers=headers, content=body)
        return Response(result.content, result.status_code, media_type=result.headers.get("content-type"))

    def server_status():
        return {"settings": config.settings.model_dump(), "listeners": config.startup.model_dump(),
                "addresses": listener_addresses(config.startup), "tunnel": runtime.tunnel.status(),
                "scheduler": runtime.scheduler.status()}

    @app.get("/manage/status", dependencies=[Depends(login)])
    async def status():
        return server_status()

    @app.get("/manage/live", dependencies=[Depends(login)])
    async def live_activity(request: Request):
        if "text/event-stream" not in request.headers.get("accept", ""):
            return runtime.scheduler.live()

        async def events():
            while True:
                yield "data: " + json.dumps(runtime.scheduler.live()) + "\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.get("/manage/prisma", dependencies=[Depends(login)])
    async def prisma_models():
        if not config.settings.prisma_playground:
            raise HTTPException(404, "PrismML Playground is disabled")
        return prisma.choices(runtime.api, Principal("admin"))

    @app.get("/manage/activity", dependencies=[Depends(login)])
    async def activity(hours: int = 24, source: str = "all", model: str = "", kind: str = "", logs: bool = False):
        if hours not in {6, 24, 168, 720, 2160} or (source not in {"all", "local", "unkeyed"}
                                       and not re.fullmatch(r"[a-f0-9]{16}", source)):
            raise HTTPException(400, "Invalid activity filter")
        if (len(model) > 63 or kind not in {"", "llm", "embeddings", "ocr", "stt", "tts", "image", "music", "web", "other"}):
            raise HTTPException(400, "Invalid model or category filter")
        monitor = runtime.monitoring
        history = (monitor.activity(hours, source, model, kind) if config.settings.statistics else None)
        rows = (await asyncio.to_thread(monitor.recent_logs, hours, source, model, kind)
                if logs and config.settings.request_logging else [])
        return {"resources": monitor.resources, "scheduler": runtime.scheduler.status(), "activity": history,
                "logging": config.settings.request_logging, "log_error": monitor.log_error, "logs": rows,
                "statistics_error": monitor.statistics_error,
                "retention_days": {"statistics": config.settings.statistics_retention_days,
                                   "requests": config.settings.log_retention_days},
                "keys": [{"id": item["id"], "label": item["label"]} for item in config.credentials["keys"]],
                "models": [{"id": profile.id, "title": profile.title, "kind": profile.kind}
                           for profile in config.profiles.values()]}

    @app.get("/manage/data", dependencies=[Depends(login)])
    async def state():
        profiles = [{"id": profile.id, "title": profile.title, "kind": profile.kind,
                     "enabled": config.enabled(profile), "priority": config.priority(profile),
                     "available": config.available(profile), "modes": profile.modes,
                     "context": profile.context, "max_context": profile.max_context,
                     "context_presets": profile.context_aliases(), "details": profile.details,
                     "expert_profiles": expert_profiles.supported(profile)}
                    for profile in config.profiles.values()]
        return {**server_status(), "profiles": profiles, "keys": [public_key(entry) for entry in config.credentials["keys"]],
                "models": runtime.api.catalog(Principal("admin"), include_unavailable=True),
                "endpoints": sorted(ENDPOINTS), "needs_password": not bool(config.credentials.get("password")),
                "key_recovery_available": key_recovery_available(),
                "stats": runtime.monitoring.legacy_buckets() if config.settings.statistics else {}}

    @app.get("/manage/expert-profiles/{model}", dependencies=[Depends(login)])
    async def list_expert_profiles(model: str):
        profile = expert_profiles.resolve(config, model)
        return runtime.scheduler.experts.status(profile, runtime.scheduler)

    @app.post("/manage/expert-profiles/{model}", dependencies=[Depends(login)])
    async def change_expert_profiles(model: str, request: Request):
        profile = expert_profiles.resolve(config, model)
        return runtime.scheduler.experts.change(profile, runtime.scheduler, await json_object(request, config))

    @app.get("/manage/expert-profiles/{model}/{identifier}", dependencies=[Depends(login)])
    async def export_expert_profile(model: str, identifier: str):
        profile = expert_profiles.resolve(config, model)
        return runtime.scheduler.experts.export(profile.id, identifier)

    @app.put("/manage/settings", dependencies=[Depends(login)])
    async def settings(request: Request):
        data = await json_object(request, config)
        previous = config.settings
        try:
            config.save_settings(data)
        except ValidationError as exc:
            raise HTTPException(400, "; ".join(error["msg"] for error in exc.errors())) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        runtime.monitoring.apply_retention(previous)
        return {"saved": True, "restart_required": any(
            getattr(config.startup, name) != getattr(config.settings, name)
            for name in ("api_host", "api_port", "admin_host", "admin_port", "tunnel_port", "playground_origins")
        )}

    @app.post("/manage/profiles/reload", dependencies=[Depends(login)])
    async def reload_profiles():
        try:
            profiles = config.read_profiles()
        except (ValueError, OSError) as exc:
            raise HTTPException(400, "Profile file is invalid") from exc
        config.profiles = profiles
        return {"count": len(profiles)}

    def profile_payload(profile):
        return {"config": {**profile.model_dump(),
                           "context_variants": [
                               {**row.model_dump(), "enabled": config.settings.model_overrides.get(row.id, {})
                                                               .get("enabled", row.enabled)}
                               for row in profile.fixed_contexts()]},
                "revision": hashlib.sha256(profile.model_dump_json().encode()).hexdigest()}

    @app.get("/manage/profiles/{identifier}", dependencies=[Depends(login)])
    async def get_profile(identifier: str):
        profile = config.profiles.get(identifier)
        if profile is None:
            raise HTTPException(404, "Unknown profile")
        return profile_payload(profile)

    @app.put("/manage/profiles/{identifier}", dependencies=[Depends(login)])
    async def put_profile(identifier: str, request: Request):
        data = await json_object(request, config)
        profile = config.profiles.get(identifier)
        if profile is None:
            raise HTTPException(404, "Unknown profile")
        if data.pop("revision", None) != profile_payload(profile)["revision"]:
            raise HTTPException(409, "Il profilo è cambiato. Ricaricalo prima di salvare.")
        try:
            return profile_payload(config.save_profile(identifier, data))
        except ValidationError as exc:
            raise HTTPException(400, "; ".join(error["msg"] for error in exc.errors())) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/manage/aliases", dependencies=[Depends(login)])
    async def put_aliases(request: Request):
        aliases = await json_object(request, config)
        try:
            config.save_settings({**config.settings.model_dump(), "model_aliases": aliases})
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, "Gli alias richiedono ID univoci e modelli esistenti.") from exc
        return {"saved": True}

    @app.put("/manage/password", dependencies=[Depends(login)])
    async def password(request: Request):
        body = await json_object(request, config)
        value = body.get("password", "")
        try:
            if not isinstance(value, str):
                raise ValueError("Invalid password")
            config.change_password(value)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"saved": True}

    def key_permissions(data):
        label = data.get("label")
        models, endpoints = data.get("models", ["*"]), data.get("endpoints", ["*"])
        scope = data.get("model_scope", "profile")
        if scope not in {"exact", "profile"}:
            raise HTTPException(400, "Invalid model scope")
        if not isinstance(label, str) or not label.strip() or len(label) > LABEL_LIMIT:
            raise HTTPException(400, "Enter a key label")
        if scope == "exact":
            valid = {row["id"] for row in runtime.api.catalog(Principal("admin"), include_unavailable=True)}
        else:
            _, fixed = config.selectors(config.profiles)
            valid = set(config.profiles) | {name for name, (_, variant) in fixed.items() if variant.legacy}
        if not (isinstance(models, list) and all(isinstance(item, str) and
                                               (item == "*" or item in valid) for item in models)):
            raise HTTPException(400, "Invalid model permissions")
        if not (isinstance(endpoints, list) and all(isinstance(item, str) and
                                                  (item == "*" or item in ENDPOINTS) for item in endpoints)):
            raise HTTPException(400, "Invalid endpoint permissions")
        return label.strip(), list(dict.fromkeys(models)), list(dict.fromkeys(endpoints)), scope

    def key_index(entries, identifier):
        for index, entry in enumerate(entries):
            if entry["id"] == identifier:
                return index
        raise HTTPException(404, "Unknown key")

    def recovery_option(data, default=False):
        value = data.get("recoverable", default)
        if type(value) is not bool:
            raise HTTPException(400, "Invalid recovery option")
        return value

    @app.post("/manage/keys", dependencies=[Depends(login)])
    async def create_key(request: Request):
        data = await json_object(request, config)
        permissions = key_permissions(data)
        recoverable = recovery_option(data)
        if recoverable:
            require_key_recovery()
        try:
            return issue_key(config, *permissions, recoverable=recoverable)
        except ValueError as exc:
            raise HTTPException(409, "Windows non ha potuto salvare la copia cifrata.") from exc

    @app.put("/manage/keys/{identifier}", dependencies=[Depends(login)])
    async def update_key(identifier: str, request: Request):
        data = await json_object(request, config)
        label, models, endpoints, scope = key_permissions(data)
        entries = config.credentials["keys"].copy()
        index = key_index(entries, identifier)
        entry = {**entries[index], "label": label, "models": models, "endpoints": endpoints, "model_scope": scope}
        previously_recoverable = bool(entry.get("protected_token"))
        recoverable = recovery_option(data, previously_recoverable)
        if recoverable and not previously_recoverable:
            raise HTTPException(409, "Ruota la chiave per salvarne una copia cifrata.")
        if not recoverable:
            entry.pop("protected_token", None)
        entries[index] = entry
        config.save_credentials({**config.credentials, "keys": entries})
        return public_key(entry)

    @app.post("/manage/keys/{identifier}/reveal", dependencies=[Depends(login)])
    async def reveal_api_key(identifier: str):
        require_key_recovery()
        entries = config.credentials["keys"]
        entry = entries[key_index(entries, identifier)]
        if not entry.get("protected_token"):
            raise HTTPException(409, "Questa chiave non ha una copia cifrata.")
        try:
            return {"token": reveal_key(entry)}
        except ValueError as exc:
            raise HTTPException(409, "L’account Windows non riesce a recuperare questa chiave. Puoi ruotarla.") from exc

    @app.post("/manage/keys/{identifier}/rotate", dependencies=[Depends(login)])
    async def rotate_api_key(identifier: str, request: Request):
        data = await json_object(request, config)
        entries = config.credentials["keys"].copy()
        index = key_index(entries, identifier)
        entry = entries[index]
        recoverable = recovery_option(data, bool(entry.get("protected_token")))
        if recoverable:
            require_key_recovery()
        try:
            entries[index], token = replace_key_token(entry, recoverable=recoverable, machine=config.service_secrets)
        except ValueError as exc:
            raise HTTPException(409, "Windows non ha potuto salvare la copia cifrata.") from exc
        config.save_credentials({**config.credentials, "keys": entries})
        return {**public_key(entries[index]), "token": token}

    @app.delete("/manage/keys/{identifier}", dependencies=[Depends(login)])
    async def delete_key(identifier: str):
        keys = config.credentials["keys"]
        new = [entry for entry in keys if entry["id"] != identifier]
        if len(new) == len(keys):
            raise HTTPException(404)
        config.save_credentials({**config.credentials, "keys": new})
        runtime.responses.revoke(identifier)
        for job in tuple(runtime.media.jobs.values()):
            if job.owner == identifier:
                await runtime.media.cancel(job)
                runtime.media.jobs.pop(job.id, None)
        return {"revoked": True}

    @app.post("/manage/tunnel", dependencies=[Depends(login)])
    async def start_tunnel(request: Request):
        body = await json_object(request, config)
        await runtime.tunnel.start(body.get("mode"), body.get("token"))
        return runtime.tunnel.status()

    @app.put("/manage/tunnel/config", dependencies=[Depends(login)])
    async def configure_tunnel(request: Request):
        if not is_local(request):
            raise HTTPException(403, "Save the connector token from the local console")
        body = await json_object(request, config)
        try:
            await asyncio.to_thread(runtime.tunnel.credentials.save, body.get("token"), body.get("autostart", False),
                                    forget=body.get("forget", False))
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return runtime.tunnel.status()

    @app.delete("/manage/tunnel", dependencies=[Depends(login)])
    async def stop_tunnel():
        await runtime.tunnel.stop()
        return {"running": False}

    @app.post("/manage/playground", dependencies=[Depends(login)])
    async def playground(request: Request):
        body = await json_object(request, config)
        body["stream"] = False
        return await runtime.api.chat(CHAT, body, Principal("admin"))

    @app.post("/manage/pause", dependencies=[Depends(login)])
    async def pause(request: Request):
        if not is_local(request):
            raise HTTPException(403, "The resource control endpoint is local only")
        data = await json_object(request, config)
        if not isinstance(data.get("paused"), bool):
            raise HTTPException(400, "Expected paused boolean")
        await runtime.scheduler.hold("manual", data["paused"])
        return runtime.scheduler.status()

    @app.post("/tray/shutdown")
    async def shutdown(request: Request):
        token = request.headers.get("x-tray-key", "")
        if not is_local(request) or not runtime.tray_token or not secrets.compare_digest(
            token.encode(), runtime.tray_token.encode()
        ):
            raise HTTPException(403)
        runtime.stop.set()
        return {"stopping": True}

    return app
