import asyncio
import re
import time
import uuid
from collections import deque
from contextvars import ContextVar

from fastapi import HTTPException, Request
from starlette.datastructures import Headers, MutableHeaders

ID = re.compile(r"[a-f0-9]{32}")
TTL = 120
LIMIT = 1024
current = ContextVar("request_progress", default=None)
request_id = ContextVar("inference_request_id", default=None)

PREFILL = re.compile(rb"prompt processing,\s+n_tokens\s*=\s*(\d+),\s*progress\s*=\s*(\d+(?:\.\d+)?)")
DECODE = re.compile(rb"\bn_gen\s*=\s*(\d+),\s*tg\s*=\s*(\d+(?:\.\d+)?) t/s")


class Progress:
    def __init__(self):
        now = time.monotonic()
        self.started = self.changed = now
        self.phase = "received"
        self.steps = deque([self.phase], maxlen=16)
        self.finished = None
        self.http_status = None
        self.device = None
        self.model = None
        self.position = None
        self.details = {}
        self.timings = {}

    def set(self, phase, **details):
        if self.finished is not None:
            return
        if self.phase != phase:
            self.phase = phase
            self.changed = time.monotonic()
            self.steps.append(phase)
            self.details.clear()
            self.position = None
        self.details.update(details)

    def finish(self, status):
        if self.finished is not None:
            return
        self.set("cancelled" if status == 499 else "failed" if status >= 400 else "completed")
        self.http_status = status
        self.finished = time.monotonic()

    def snapshot(self):
        end = self.finished if self.finished is not None else time.monotonic()
        data = {"phase": self.phase, "elapsed_ms": round((end - self.started) * 1000),
                "phase_elapsed_ms": round((end - self.changed) * 1000), "steps": list(self.steps)}
        for key in ("model", "device", "http_status"):
            if (value := getattr(self, key)) is not None:
                data[key] = value
        if self.position is not None and (position := self.position()) is not None:
            data["queue_position"] = position
        if self.timings:
            data["timings"] = self.timings.copy()
        return {**data, **self.details}


def stage(phase, **details):
    if (trace := current.get()) is not None:
        trace.set(phase, **details)


def engine_line(trace, line):
    if trace is None or trace.phase not in {"inference", "prefill", "generation"}:
        return
    if match := DECODE.search(line):
        trace.set("generation", generated_tokens=int(match[1]), tokens_per_second=float(match[2]))
    elif trace.phase != "generation" and (match := PREFILL.search(line)):
        trace.set("prefill", prompt_tokens=int(match[1]), percent=round(float(match[2]) * 100))


def measure(fields, name, value, *, integer=False):
    if (type(value) is int or (not integer and type(value) is float)) and 0 <= value < 1e12:
        fields[name] = value


def strata_event(trace, live):
    if not isinstance(live, dict):
        return
    fields = {}
    measure(fields, "cached_tokens", live.get("reused"), integer=True)
    if live.get("state") == "reading" and trace.phase != "generation":
        measure(fields, "prompt_tokens", live.get("prompt_read"), integer=True)
        measure(fields, "prompt_total_tokens", live.get("prompt_total") or live.get("prompt_tokens"), integer=True)
        processed, total = fields.get("prompt_tokens"), fields.get("prompt_total_tokens")
        if processed is not None and total and processed <= total:
            fields["percent"] = round(processed * 100 / total)
        measure(fields, "tokens_per_second", live.get("prefill_tok_s_mean"))
        trace.set("prefill", **fields)
    elif live.get("state") == "generating":
        measure(fields, "generated_tokens", live.get("generated"), integer=True)
        measure(fields, "tokens_per_second", live.get("tok_s"))
        measure(fields, "mean_tokens_per_second", live.get("tok_s_mean"))
        trace.set("generation", **fields)


def final_timings(trace, timings):
    if trace is None or not isinstance(timings, dict):
        return
    for key in ("prompt_n", "predicted_n", "cache_n", "draft_n", "draft_n_accepted"):
        measure(trace.timings, key, timings.get(key), integer=True)
    for key in ("prompt_ms", "predicted_ms", "prompt_per_second", "predicted_per_second"):
        measure(trace.timings, key, timings.get(key))


def stream_event(trace, event):
    info = event.get("prompt_progress")
    if trace.phase != "generation" and isinstance(info, dict):
        processed, total = info.get("processed"), info.get("total")
        if type(processed) is int and type(total) is int and total > 0 and 0 <= processed <= total:
            trace.set("prefill", percent=round(processed / total * 100), prompt_tokens=processed)
    for choice in event.get("choices") or ():
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if choice.get("text") or (isinstance(delta, dict) and any(
            delta.get(key) for key in ("content", "reasoning_content", "reasoning", "tool_calls")
        )):
            trace.set("generation")
            break


class Requests:
    def __init__(self):
        self.items = {}

    def prune(self):
        horizon = time.monotonic() - TTL
        for key, trace in tuple(self.items.items()):
            if trace.finished is not None and trace.finished <= horizon:
                del self.items[key]

    async def watch(self):
        while True:
            await asyncio.sleep(5)
            self.prune()

    def begin(self, owner, identifier):
        self.prune()
        key = (owner, identifier)
        if key in self.items:
            raise HTTPException(409, "Choose a new request ID")
        if len(self.items) >= LIMIT:
            for candidate, trace in self.items.items():
                if trace.finished is not None:
                    del self.items[candidate]
                    break
            else:
                raise HTTPException(429, "Request status capacity reached")
        self.items[key] = Progress()
        return self.items[key]

    def lookup(self, owner, identifier):
        self.prune()
        if not ID.fullmatch(identifier) or (trace := self.items.get((owner, identifier))) is None:
            raise HTTPException(404, "Request status unavailable")
        return {"id": identifier, **trace.snapshot()}


class Middleware:
    def __init__(self, app, *, api, paths):
        self.app, self.api, self.paths = app, api, paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return
        identifier = Headers(scope=scope).get("x-inference-request-id")
        if identifier is None:
            if not self.api.config.settings.request_logging:
                await self.app(scope, receive, send)
                return
            correlation = request_id.set(uuid.uuid4().hex)
            try:
                await self.app(scope, receive, send)
            finally:
                request_id.reset(correlation)
            return
        request = Request(scope)
        try:
            from . import media_mcp

            principal = media_mcp.authenticate(self.api, request) if scope["path"] == media_mcp.PATH else self.api.principal(request)
            if not ID.fullmatch(identifier):
                raise HTTPException(400, "X-Inference-Request-ID must contain 32 lowercase hexadecimal characters")
            trace = self.api.runtime.requests.begin(principal.id, identifier)
        except HTTPException as error:
            response = await self.api.error_response(request, error)
            await response(scope, receive, send)
            return
        token = current.set(trace)
        correlation = request_id.set(identifier)
        status = 200
        disconnected = False

        async def receive_with_disconnect():
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def report(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Inference-Request-ID"] = identifier
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                trace.finish(499 if disconnected else status)
            await send(message)

        try:
            await self.app(scope, receive_with_disconnect, report)
        except asyncio.CancelledError:
            trace.finish(499)
            raise
        except Exception:
            trace.finish(500)
            raise
        finally:
            trace.finish(499 if disconnected else status)
            current.reset(token)
            request_id.reset(correlation)
