from contextlib import suppress
import html
import json
import re
import secrets
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from .config import PACKAGE_ROOT
from .security import Principal


ROOT = "/prisma"
MODEL_KINDS = ("llm", "ocr")
GET_API = {"props", "models", "v1/models", "slots", "health"}
GENERATE = {"v1/chat/completions", "v1/completions", "completion"}
PROMPT_API = {"tokenize", "detokenize", "apply-template"}
EXACT_ASSETS = {"favicon.ico", "favicon.svg", "manifest.webmanifest", "apple-touch-icon-180x180.png"}
ASSET_PATH = re.compile(r"(?:_app|assets|icons|fonts)/[a-zA-Z0-9._/-]+")
SPLASH = re.compile(r"apple-splash-[a-zA-Z0-9-]+\.png")
DEEP_LINK = re.compile(r"(?:chat|settings|about)(?:/[a-zA-Z0-9._-]+)*")
DYNAMIC_BASE = re.compile(r"""base:\s*new URL\(\s*['"]\.['"],\s*location\s*\)\.pathname\.slice\(\s*0,\s*-1\s*\)""")


def supports(profile):
    if not profile or profile.kind not in MODEL_KINDS or profile.adapter != "http" or not profile.command:
        return False
    executable = PurePosixPath(profile.command[0].replace("\\", "/").lower())
    return executable.stem == "llama-server" and any("prismml" in part for part in executable.parts[:-1])


def choices(api, principal):
    profiles = []
    for row in api.catalog(principal):
        if row["variant"] not in {"model", "context"} or ROOT not in row["endpoints"]:
            continue
        if supports(api.config.profiles.get(row["base_model"])):
            profiles.append({key: row[key] for key in ("id", "title", "kind", "context_length")})
    available = {row["id"] for row in profiles}
    fallback = api.config.settings.model_aliases.get("chat")
    default = next((name for name in (api.config.settings.custom_model, fallback) if name in available), None)
    return {"models": profiles, "default": default or (profiles[0]["id"] if profiles else None)}


def page_content(source, base):
    nonce = secrets.token_urlsafe(18)
    prefix = html.escape(base, quote=True)
    source = re.sub(r"<base\b[^>]*>", "", source, flags=re.IGNORECASE)
    source = re.sub(r"<script(?=[\s>])", f'<script nonce="{nonce}"', source, flags=re.IGNORECASE)
    source = DYNAMIC_BASE.sub(lambda _: f"base: {json.dumps(base.rstrip('/'))}", source)
    source = re.sub(r"""((?:src|href)=["'])/(?=(?:_app|assets|icons|fonts)/)""",
                    lambda match: match[1] + prefix, source)
    loader = f'<base href="{prefix}"><script src="{prefix}_inferencebox.js" data-base="{prefix}"></script>'
    source = re.sub(r"<head\b[^>]*>", lambda match: match[0] + loader, source, count=1, flags=re.IGNORECASE)
    policy = (f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
              "img-src 'self' data: blob:; media-src 'self' blob: data:; font-src 'self' data:; "
              "connect-src 'self'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'; worker-src 'self' blob:")
    return Response(source, media_type="text/html", headers={"Content-Security-Policy": policy,
                    "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


def install(app, api, login=None):
    dependencies = [Depends(login)] if login else []

    def authorize(request):
        if api.strict or not api.config.settings.prisma_playground:
            raise HTTPException(404, "PrismML Playground is disabled")
        return Principal("admin") if login else api.principal(request)

    def target(request, identifier):
        principal = authorize(request)
        profile, mode = api.model({"model": identifier}, principal, ROOT, MODEL_KINDS)
        if not supports(profile):
            raise HTTPException(404, "This model does not use PrismML chat")
        return principal, profile, mode

    @app.get(ROOT, dependencies=dependencies)
    @app.get(ROOT + "/", dependencies=dependencies)
    async def open_default(request: Request, model: str | None = None):
        principal = authorize(request)
        if model is None:
            model = choices(api, principal)["default"]
        if not model:
            raise HTTPException(404, "No PrismML models available")
        target(request, model)
        return RedirectResponse(f"{ROOT}/{quote(model, safe='')}/", status_code=303)

    @app.get(ROOT + "/{identifier}/", dependencies=dependencies)
    @app.get(ROOT + "/{identifier}/{asset:path}", dependencies=dependencies)
    async def read(request: Request, identifier: str, asset: str = ""):
        _, profile, mode = target(request, identifier)
        if asset == "_inferencebox.js":
            return FileResponse(PACKAGE_ROOT / "ui/prisma-bridge.js", media_type="text/javascript",
                                headers={"Cache-Control": "no-store"})
        index = not asset or DEEP_LINK.fullmatch(asset)
        get_api = asset in GET_API
        is_static = asset in EXACT_ASSETS or SPLASH.fullmatch(asset) or ASSET_PATH.fullmatch(asset)
        if ".." in asset.split("/") or not (index or get_api or is_static):
            raise HTTPException(404)
        path = "/" + ("" if index else asset)
        worker = api.scheduler.workers.get(mode)
        reply = None
        if worker and worker.profile == profile and worker.process.returncode is None and mode in api.scheduler.active:
            # Read-only UI polling must not queue behind its own generation.
            with suppress(httpx.RequestError):
                reply = await api.client.get(worker.url + path, timeout=3)
        if reply is None:
            async with api.scheduler.slot(profile, mode):
                worker = await api.scheduler.server(profile, mode)
                try:
                    reply = await api.client.get(worker.url + path, timeout=10)
                except httpx.RequestError as exc:
                    raise HTTPException(502, "PrismML UI unavailable") from exc
        media_type = reply.headers.get("content-type", "application/octet-stream")
        if index and reply.is_success and media_type.startswith("text/html"):
            return page_content(reply.text, f"{ROOT}/{quote(identifier, safe='')}/")
        if not index and media_type.startswith("text/html"):
            raise HTTPException(404, "PrismML resource unavailable")
        return Response(reply.content, status_code=reply.status_code, headers={
            "Content-Type": media_type, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post(ROOT + "/{identifier}/{route:path}", dependencies=dependencies)
    async def write(request: Request, identifier: str, route: str):
        from .api import json_object, sanitize_messages

        if route not in GENERATE | PROMPT_API:
            raise HTTPException(404)
        principal, profile, mode = target(request, identifier)
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "PrismML requires a same-origin request")
        data = await json_object(request, api.config)
        if route == "v1/chat/completions":
            sanitize_messages(data)
        if set(data) & {"media_paths", "image_data", "slot_id", "id_slot"}:
            raise HTTPException(400, "The gateway owns model selection, media files and slots")
        if route in PROMPT_API:
            async with api.scheduler.slot(profile, mode):
                worker = await api.scheduler.server(profile, mode)
                try:
                    reply = await api.client.post(worker.url + "/" + route, json=data, timeout=10)
                except httpx.RequestError as exc:
                    raise HTTPException(502, "PrismML UI unavailable") from exc
            return Response(reply.content, status_code=reply.status_code, media_type="application/json")
        data["model"] = profile.upstream_model or profile.id
        data["cache_prompt"] = api.config.settings.prefix_cache
        return await api.relay(profile, mode, "/" + route, data=data, stream=data.get("stream") is True,
                               label=ROOT, engine_route=True, principal=principal)
