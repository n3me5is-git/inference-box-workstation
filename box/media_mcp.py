import asyncio
import base64
import json
import re
from contextlib import aclosing, suppress

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from . import VERSION, ffmpeg_jobs, native, web_tools
from .security import principal_for, trusted_peer

PATH = "/mcp/media"
KINDS = {
    "speech": ("tts", "Synthesize or clone speech. Choose an installed voice or attach a reference WAV."),
    "transcribe": ("stt", "Transcribe a WAV, with optional timing or diarization. Use operation=align with "
                          "WhisperX to align an existing script without retranscribing."),
    "ocr": ("ocr", "Read a document image with an OCR model. Send image data inside native chat messages."),
    "embeddings": ("embeddings", "Embed text or supported inline media for semantic search."),
    "image": ("image", "Queue image generation, editing or reference-based generation."),
    "music": ("music", "Queue music generation or processing from uploaded audio."),
    "separate_audio": ("audio-separation", "Split vocals and accompaniment, split two speakers, or denoise audio."),
}
JOB_ID = re.compile(r"[a-f0-9]{32}")
ARTIFACT_ROOT = "inference-box://artifacts/"
MAX_INLINE_BYTES = 16 * 2**20
VERSIONS = {"2025-03-26", "2025-06-18", web_tools.MCP_VERSION}
QUEUED_TOOLS = {"image", "music", "separate_audio"}
DEFAULT_JOB_WAIT = 5
MAX_JOB_WAIT = 25


def tool(name, description, properties, required=(), *, read_only=False):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                            "additionalProperties": False},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": name == "job_cancel",
                            "openWorldHint": False}}


NATIVE_ARGS = {
    "model": {"type": "string", "description": "Catalog ID or permitted device or user alias."},
    "device": {"type": "string", "enum": ["auto", "cpu", "gpu"]},
    "operation": {"type": "string", "description": "Operation reported by help for this model."},
    "parameters": {"type": "object", "description": "Native engine fields listed by help and the model spec."},
    "attachments": {"type": "object", "description": "Base64 uploads keyed by the model's attachment names."},
}
JOB_ARG = {"type": "string", "pattern": "^[a-f0-9]{32}$", "description": "The ID returned when the media job was queued."}
JOBS = {
    "job_status": tool("job_status", "Inspect your job without taking a worker slot.", {"job_id": JOB_ARG},
                       ["job_id"], read_only=True),
    "job_wait": tool("job_wait", "Wait briefly for an existing job. If it is queued or running, wait again "
                     "with the same job ID. Use job_result once it has completed.",
                     {"job_id": JOB_ARG, "timeout_seconds": {"type": "number", "minimum": 0,
                                                            "maximum": MAX_JOB_WAIT, "default": DEFAULT_JOB_WAIT}},
                     ["job_id"], read_only=True),
    "job_result": tool("job_result", "Read your finished artifact or select one audio stem.",
                       {"job_id": JOB_ARG, "inline": {"type": "boolean", "default": False},
                        "stem": {"type": "string", "description": "Optional stem with result_format=files."}},
                       ["job_id"], read_only=True),
    "job_cancel": tool("job_cancel", "Cancel your job and delete its output.", {"job_id": JOB_ARG}, ["job_id"]),
}
HELP = tool("help", "List tools, parameter schemas, permitted models and model-specific native capabilities.",
            {"tool": {"type": "string"}, "model": {"type": "string"}}, read_only=True)
SCHEMAS = {name: tool(name, description + (
    " Returns a job ID immediately. Use job_wait with that ID, then job_result when completed."
    if name in QUEUED_TOOLS else ""), NATIVE_ARGS, ["model"]) for name, (_, description) in KINDS.items()}
FFMPEG_TOOLS = {
    "ffmpeg_upload": tool("ffmpeg_upload", "Reserve an FFmpeg upload. Send the file as raw HTTP PUT chunks to "
                          "upload_url with ?offset=0 and advance by the offset returned by the server. "
                          "Files up to 8 MB can be sent inline with data_base64.",
                          {"format": {"type": "string"}, "size": {"type": "number"},
                           "data_base64": {"type": "string"}}, ["format", "size"]),
    "ffmpeg_transcode": tool("ffmpeg_transcode", "Transcode uploaded files. Use job_wait and job_result. "
                             "GET each returned asset URL with the same API key. A complete download removes that file.",
                             {"inputs": {"type": "array", "items": {"type": "string"}},
                              "outputs": {"type": "array", "items": {"type": "object", "required": ["filename", "format"],
                                           "properties": {"filename": {"type": "string"}, "format": {"type": "string",
                                                                                                       "enum": sorted(ffmpeg_jobs.MIME)}}}},
                              "args": {"type": "array", "items": {"type": "string"},
                                       "description": "Use -i as a bare input marker and @output as an output marker."},
                              "device": {"type": "string", "enum": ["auto", "gpu", "cpu"]}}, ["inputs", "outputs"]),
}


def examples_for(model, kind, capabilities):
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,<PNG_BASE64>"}}
    wav = "data:audio/wav;base64,<WAV_BASE64>"
    if kind == "audio-separation":
        return [{"model": model, "operation": capabilities["operations"][0],
                 "parameters": {"stem": "all", "result_format": "files"}, "attachments": {"audio": wav}}]
    if kind == "image":
        example = {"model": model, "parameters": {"prompt": "A blue glass vase", "size": capabilities["default_size"]}}
        if preset := capabilities.get("default_sampling_preset"):
            example["parameters"]["engine_options"] = {"sampling_preset": preset}
        if "reference_images" in capabilities["attachments"]:
            return [example, {**example, "attachments": {"reference_images": [image["image_url"]["url"]]}}]
        return [example]
    if kind == "embeddings":
        out = [{"model": model, "parameters": {"input": ["testo di esempio"], "encoding_format": "float"}}]
        inputs = []
        if "image" in capabilities["modalities"]:
            inputs.append({"content": [image]})
        if "audio" in capabilities["modalities"]:
            inputs.append({"content": [{"type": "input_audio", "input_audio": {"data": wav}}]})
        if inputs:
            out.append({"model": model, "parameters": {"input": inputs, "encoding_format": "float"}})
        return out
    if kind == "ocr":
        return [{"model": model, "operation": "chat", "parameters": {"messages": [{"role": "user",
                 "content": [{"type": "text", "text": "Trascrivi la pagina"}, image]}]}}]
    if kind == "stt":
        params = {"language": "it", "response_format": "verbose_json"}
        if "char" in capabilities.get("timestamp_granularities", []):
            params["timestamp_granularities"] = ["word", "segment", "char"]
        rows = [{"model": model, "parameters": params, "attachments": {"audio": wav}}]
        if "align" in capabilities["operations"]:
            rows.append({"model": model, "operation": "align", "parameters": {
                "language": "it", "text": "Testo pronunciato nella registrazione."}, "attachments": {"audio": wav}})
        return rows
    if kind == "tts":
        args = {"input": "Questa è una prova in italiano.", "language": "it"}
        if voice := capabilities.get("default_voice"):
            args["voice"] = voice
        return [{"model": model, "parameters": args}]
    return [{"model": model, "parameters": {"caption": "Ambient strumentale", "duration": 15}}]


def model_rows(api, principal):
    supported = {kind for kind, _ in KINDS.values()}
    return [row for row in api.catalog(principal) if row["kind"] in supported and PATH in row["endpoints"]]


def catalog_tools(rows, ffmpeg=False):
    kinds = {row["kind"] for row in rows}
    return {entry["name"]: entry for entry in (
        HELP, *(schema for name, schema in SCHEMAS.items() if KINDS[name][0] in kinds),
        *(FFMPEG_TOOLS.values() if ffmpeg else ()), *JOBS.values()
    )}


def json_result(data, *, content=None):
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}, *(content or [])], "structuredContent": data}


def help_result(api, args, rows, tools):
    tool_name, model = args.get("tool"), args.get("model")
    if tool_name is not None and (not isinstance(tool_name, str) or tool_name not in tools):
        raise HTTPException(404, "Tool unavailable")
    if model is not None:
        rows = [row for row in rows if row["id"] == model]
        if not rows:
            raise HTTPException(404, "Model unavailable")
    if tool_name in KINDS:
        rows = [row for row in rows if row["kind"] == KINDS[tool_name][0]]
    groups = {}
    for row in rows:
        profile = groups.get(row["base_model"])
        if profile is None:
            base, _ = api.config.resolve(row["base_model"])
            profile = {"profile": row["base_model"], "title": row["title"], "kind": row["kind"],
                       "tool": next(name for name, (kind, _) in KINDS.items() if kind == row["kind"]),
                       "models": [], "capabilities": native.describe(api.config, base)}
            profile["examples"] = examples_for(row["id"], row["kind"], profile["capabilities"])
            groups[row["base_model"]] = profile
        profile["models"].append({"id": row["id"], "devices": row["devices"]})
    return json_result({
        "tools": [tools[tool_name]] if tool_name else list(tools.values()), "profiles": list(groups.values()),
        "jobs": {"lifecycle": ["queued", "running", "completed", "failed", "cancelled"],
                 "wait": {"tool": "job_wait", "timeout_seconds_default": DEFAULT_JOB_WAIT,
                          "timeout_seconds_max": MAX_JOB_WAIT, "poll_again_if_pending": True,
                          "timeout_cancels_job": False},
                 "download": {"tool": "job_result", "http_path": "/v1/artifacts/{job_id}",
                              "authentication": "Same bearer as the original call",
                              "mime_types": ["image/png", "audio/wav", "application/zip"]},
                 "errors": {"fields": ["error", "error_status"], "expired_http_status": 404},
                 "cancel": {"tool": "job_cancel", "http_method": "DELETE", "http_path": "/v1/jobs/{job_id}"},
                 "expires_in_seconds": api.config.settings.artifact_ttl_seconds},
        "continuation": "Resume the agent with the tool output and conversation history. "
                        "A pending completion waits for the selected worker.",
    })


def format_job(job):
    payload = job.public()
    if job.status in {"queued", "running"}:
        payload["next_tool"] = {"name": "job_wait", "arguments": {"job_id": job.id}}
    if job.status == "completed":
        if job.kind == "ffmpeg":
            payload["next_tool"] = {"name": "job_result", "arguments": {"job_id": job.id}}
            return payload
        if job.audio_result_format == "files":
            for entry in payload["result"]["files"]:
                entry["uri"] = ARTIFACT_ROOT + job.id + "/" + entry["stem"]
        else:
            payload["result"]["uri"] = ARTIFACT_ROOT + job.id
        payload["next_tool"] = {"name": "job_result", "arguments": {"job_id": job.id}}
    return payload


def owned(api, principal, identifier):
    if not isinstance(identifier, str) or not JOB_ID.fullmatch(identifier):
        raise HTTPException(404, "Job not found")
    job = api.media.owned(identifier, principal)
    if job.endpoint not in {PATH, ffmpeg_jobs.JOBS}:
        raise HTTPException(404, "Job not found")
    return job


def artifact_type(job):
    return job.mime_type


def artifact_data(job, path=None):
    path = path or job.file
    if job.status != "completed" or not path.is_file():
        raise HTTPException(404, "Artifact unavailable")
    if path.stat().st_size > MAX_INLINE_BYTES:
        raise HTTPException(413, "Artifact is too large to embed. Use its authenticated download path.")
    return base64.b64encode(path.read_bytes()).decode("ascii")


def job_result(job, args):
    payload = format_job(job)
    if job.status != "completed":
        return json_result(payload)
    if job.kind == "ffmpeg":
        return json_result(payload)
    if job.audio_result_format == "files":
        entries = payload["result"]["files"]
        if "stem" in args:
            path = job.stem_file(args["stem"])
            entries = [entry for entry in entries if entry["stem"] == args["stem"]]
        else:
            path = job.stem_file(entries[0]["stem"]) if len(entries) == 1 else None
        if args.get("inline") and path is not None:
            content = [{"type": "audio", "mimeType": "audio/wav", "data": artifact_data(job, path)}]
        else:
            content = [{"type": "resource_link", "uri": entry["uri"], "name": entry["stem"] + ".wav",
                        "mimeType": entry["mime_type"]} for entry in entries]
        payload["result"]["files"] = entries
        return json_result(payload, content=content)
    if "stem" in args:
        raise HTTPException(400, "Select a stem at submission or use result_format=files")
    mime = artifact_type(job)
    if args.get("inline") and mime != "application/zip":
        content = [{"type": "image" if job.kind == "image" else "audio", "mimeType": mime,
                    "data": artifact_data(job)}]
    else:
        content = [{"type": "resource_link", "uri": ARTIFACT_ROOT + job.id,
                    "name": job.file.name, "mimeType": mime}]
    return json_result(payload, content=content)


def validate(schema, args):
    properties = schema["inputSchema"]["properties"]
    if set(args) - properties.keys() or set(schema["inputSchema"]["required"]) - args.keys():
        raise HTTPException(400, "Invalid tool arguments. See help or tools/list.")
    types = {"string": (str,), "object": (dict,), "array": (list,), "number": (int, float), "boolean": (bool,)}
    for key, value in args.items():
        field = properties[key]
        if type(value) not in types[field["type"]] or ("enum" in field and value not in field["enum"]):
            raise HTTPException(400, f"Invalid {key}")


async def invoke(api, principal, name, args, request):
    if not isinstance(args, dict) or not isinstance(name, str):
        raise HTTPException(400, "Expected a tool name and an arguments object")
    schema = JOBS.get(name) or SCHEMAS.get(name) or FFMPEG_TOOLS.get(name) or (HELP if name == "help" else None)
    if not schema:
        raise HTTPException(404, "Unknown tool")
    validate(schema, args)
    if name == "help":
        rows = model_rows(api, principal)
        return help_result(api, args, rows, catalog_tools(rows, allows_ffmpeg(api, principal)))
    if name in FFMPEG_TOOLS:
        service = api.runtime.ffmpeg_jobs
        local = ffmpeg_jobs.local_request(request, api.strict)
        if name == "ffmpeg_upload":
            upload = service.create_inline(args, principal, local) if "data_base64" in args else (
                service.create_upload(args, principal, local))
            return json_result(upload.public())
        return json_result(format_job(service.submit(args, principal, local)))
    if name in JOBS:
        job = owned(api, principal, args["job_id"])
        if name == "job_wait":
            duration = args.get("timeout_seconds", DEFAULT_JOB_WAIT)
            if not 0 <= duration <= MAX_JOB_WAIT:
                raise HTTPException(400, f"timeout_seconds must be between 0 and {MAX_JOB_WAIT}")
            if job.task and duration:
                await asyncio.wait({job.task}, timeout=duration)
        elif name == "job_cancel":
            await api.media.cancel(job)
        elif name == "job_result":
            return job_result(job, args)
        return json_result(format_job(job))
    kind, _ = KINDS[name]
    if args.get("parameters", {}).get("stream_format") or args.get("parameters", {}).get("stream"):
        raise HTTPException(400, "Use the native audio streaming or WebSocket endpoint for live audio.")
    result = await api.native_inference(args, principal, endpoint=PATH, kinds=(kind,))
    mime = result.headers.get("content-type", "").split(";")[0]
    if mime == "application/json":
        data = json.loads(result.body)
        if result.status_code == 202:
            data = format_job(owned(api, principal, data["id"]))
        return json_result(data if isinstance(data, dict) else {"result": data})
    if mime.startswith("audio/"):
        if len(result.body) > MAX_INLINE_BYTES:
            raise HTTPException(413, "Audio is too large for one tool result. Use the native audio endpoint.")
        audio = {"type": "audio", "mimeType": mime, "data": base64.b64encode(result.body).decode("ascii")}
        return json_result({"model": args["model"], "mime_type": mime, "bytes": len(result.body)}, content=[audio])
    return json_result({"text": result.body.decode("utf-8", errors="replace"), "mime_type": mime})


def sse(data, event=None):
    prefix = f"event: {event}\n" if event else ""
    return prefix + "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"


async def pending(task, seconds=8):
    while not task.done():
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if not done:
            yield ": inference-box waiting\n\n"


async def keepalive(chunks, seconds=8):
    end = object()
    while True:
        task = asyncio.ensure_future(anext(chunks, end))
        try:
            async with aclosing(pending(task, seconds)) as waiting:
                async for line in waiting:
                    yield line
            chunk = await task
        finally:
            await cancel_pending(task)
        if chunk is end:
            return
        yield chunk


async def cancel_pending(task):
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


async def dispatch(api, request, body, principal):
    method, identifier, params = body.get("method"), body.get("id"), body.get("params", {})
    valid_id = identifier is None or type(identifier) in (str, int)
    if body.get("jsonrpc") != "2.0" or not isinstance(method, str) or not isinstance(params, dict) or not valid_id:
        return rpc_error(identifier if valid_id else None, -32600, "Invalid Request")
    protocol = request.headers.get("mcp-protocol-version")
    if protocol is not None and protocol not in VERSIONS:
        raise HTTPException(400, "Unsupported MCP protocol version")
    if "id" not in body:
        from fastapi import Response
        return Response(status_code=202)
    if method == "initialize":
        version = params.get("protocolVersion")
        if not isinstance(version, str) or version not in VERSIONS:
            version = web_tools.MCP_VERSION
        result = {"protocolVersion": version, "capabilities": {"tools": {}, "resources": {}},
                  "serverInfo": {"name": "inference-box-media", "version": VERSION},
                  "instructions": "Call help for native fields. Image, music, and audio separation return a job ID. "
                                  "Call job_wait with the same ID until it completes, then job_result."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(catalog_tools(model_rows(api, principal), allows_ffmpeg(api, principal)).values())}
    elif method in {"resources/list", "resources/templates/list"}:
        result = {"resources": []} if method == "resources/list" else {"resourceTemplates": [
            {"uriTemplate": ARTIFACT_ROOT + "{job_id}", "name": "Owned media job artifact"},
            {"uriTemplate": ARTIFACT_ROOT + "{job_id}/{stem}", "name": "Owned audio stem"}
        ]}
    elif method == "resources/read":
        uri = params.get("uri")
        try:
            if not isinstance(uri, str) or not uri.startswith(ARTIFACT_ROOT):
                raise HTTPException(404, "Artifact not found")
            job_id, slash, stem = uri[len(ARTIFACT_ROOT):].partition("/")
            job = owned(api, principal, job_id)
            if job.kind == "ffmpeg":
                raise HTTPException(400, "Download FFmpeg assets using their authenticated HTTP URLs")
            path = job.stem_file(stem) if slash or job.audio_result_format == "files" else job.file
            result = {"contents": [{"uri": uri, "mimeType": artifact_type(job), "blob": artifact_data(job, path)}]}
        except HTTPException as error:
            return rpc_error(identifier, -32002, str(error.detail))
    elif method == "tools/call":
        async def run():
            try:
                output = await invoke(api, principal, params.get("name"), params.get("arguments", {}), request)
            except HTTPException as error:
                output = {**json_result({"message": str(error.detail), "status": error.status_code}), "isError": True}
            except OSError:
                output = {**json_result({"message": "Artifact unavailable", "status": 404}), "isError": True}
            return {"jsonrpc": "2.0", "id": identifier, "result": output}

        accept = request.headers.get("accept", "")
        name = params.get("name")
        # Short controls can finish without opening a stream, including when a job is queued.
        use_json = isinstance(name, str) and (name in QUEUED_TOOLS or name in JOBS or name in FFMPEG_TOOLS or name == "help")
        quick_tunnel = api.strict and api.runtime.tunnel.mode == "quick"
        if ("text/event-stream" in accept and not quick_tunnel
                and not (use_json and "application/json" in accept)):
            async def events():
                task = asyncio.create_task(run())
                try:
                    yield ": inference-box\n\n"
                    async with aclosing(pending(task)) as waiting:
                        async for line in waiting:
                            yield line
                    yield sse(await task)
                finally:
                    await cancel_pending(task)
            return StreamingResponse(events(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return await run()
    else:
        return rpc_error(identifier, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": identifier, "result": result}


def rpc_error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def allows_ffmpeg(api, principal):
    return api.runtime.ffmpeg_jobs.enabled() and principal.permits(ffmpeg_jobs.JOBS)


def authenticate(api, request):
    principal = principal_for(request, api.config, strict=api.strict or not trusted_peer(request))
    principal.require(PATH)
    return principal
