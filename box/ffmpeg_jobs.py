"""Uploaded-file FFmpeg jobs. The companion's seekable WebSocket is independent."""

import asyncio
import base64
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import suppress
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse

from . import ffmpeg_contract as contract, native, progress
from .ffmpeg_bridge import resolve_executable
from .config import GPUMemory, Profile
from .engine import stop_process
from .security import local_host, trusted_peer
from .media import MediaJob

UPLOADS = "/v1/ffmpeg/uploads"
JOBS = "/v1/ffmpeg/jobs"
CHUNK_BYTES = 64_000_000
INLINE_BYTES = 8_000_000
ID = re.compile(r"[a-f0-9]{32}")
FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_ .-]{0,112}\.[A-Za-z0-9]{1,10}")
MIME = {
    "mp4": "video/mp4", "mov": "video/quicktime", "matroska": "video/x-matroska",
    "webm": "video/webm", "mpegts": "video/mp2t", "ogg": "application/ogg", "mp3": "audio/mpeg",
    "adts": "audio/aac", "flac": "audio/flac", "wav": "audio/wav",
    "srt": "application/x-subrip", "ass": "text/plain", "nut": "video/x-nut",
}
GPU_FORMATS = {"mp4", "matroska", "mov", "mpegts", "nut"}
PROFILE = Profile(id="ffmpeg", title="FFmpeg", kind="ffmpeg", modes=["cpu", "gpu"],
                  command=["{engines}/FFmpeg/runtime/ffmpeg.exe"],
                  gpu_memory=GPUMemory(vram_mib=1000, ram_mib=512), timeout_seconds=3600)


def local_request(request, strict):
    forwarded = any(name in request.headers for name in ("cf-connecting-ip", "forwarded", "x-forwarded-for"))
    return not strict and not forwarded and trusted_peer(request) and local_host(request.headers.get("host", ""))


@dataclass
class Upload:
    id: str
    owner: str
    format: str
    size: int
    directory: TemporaryDirectory
    expires: float
    offset: int = 0
    busy: bool = False

    @property
    def path(self):
        return Path(self.directory.name) / "input.media"

    def public(self):
        url = f"{UPLOADS}/{self.id}"
        return {"id": self.id, "offset": self.offset, "size": self.size, "format": self.format,
                "complete": self.offset == self.size, "expires_at": int(self.expires),
                "upload_url": url, "max_chunk_bytes": CHUNK_BYTES}


@dataclass
class Asset:
    id: str
    filename: str
    format: str
    path: Path

    def public(self, job_id):
        return {"id": self.id, "filename": self.filename, "size": self.path.stat().st_size,
                "mime_type": MIME[self.format], "url": f"{JOBS}/{job_id}/assets/{self.id}"}


@dataclass
class FileJob(MediaJob):
    uploads: tuple = ()
    assets: dict = field(default_factory=dict)
    work: TemporaryDirectory | None = None
    sending: set = field(default_factory=set)

    def public(self):
        data = super().public()
        data["object"] = "ffmpeg.job"
        if self.status == "completed":
            data["result"] = {"files": [asset.public(self.id) for asset in self.assets.values()]}
        return data

    def remove_inputs(self):
        for upload in self.uploads:
            upload.directory.cleanup()
        self.uploads = ()

    def remove_files(self):
        if self.sending:
            raise PermissionError("Download in progress")
        self.remove_inputs()
        if self.work:
            self.work.cleanup()
            self.work = None
        self.assets.clear()


class DownloadLifecycle:
    """Consume an asset after its body reaches the outer HTTP send, including on Windows."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith(JOBS + "/") or "/assets/" not in path:
            await self.app(scope, receive, send)
            return
        # sendfile delegates the body to the server without an observable completion message.
        scope = {**scope, "extensions": {}}
        disconnected, delivered, remaining, completed = False, 0, None, False

        async def tracked_receive():
            nonlocal disconnected
            message = await receive()
            disconnected |= message["type"] == "http.disconnect"
            return message

        async def tracked_send(message):
            nonlocal remaining, delivered, completed
            await send(message)
            if message["type"] == "http.response.start" and message["status"] == 200:
                remaining = next((int(value) for name, value in message["headers"] if name == b"content-length"), None)
            if message["type"] == "http.response.body" and remaining is not None:
                delivered += len(message.get("body", b""))
                if delivered == remaining and not disconnected and (claim := scope.get("ibox_ffmpeg_asset")):
                    job, asset = claim
                    job.assets.pop(asset.id, None)
                    completed = True

        try:
            await self.app(scope, tracked_receive, tracked_send)
        finally:
            if claim := scope.pop("ibox_ffmpeg_asset", None):
                finish_download(*claim, complete=completed)


def finish_download(job, asset, *, complete):
    job.sending.discard(asset.id)
    if complete:
        with suppress(OSError):
            asset.path.unlink()
            if not job.assets and not job.sending and job.work:
                job.work.cleanup()
                job.work = None


class FFmpegJobs:
    def __init__(self, runtime):
        self.runtime = runtime
        self.config = runtime.config
        self.media = runtime.media
        self.scheduler = runtime.scheduler
        self.uploads = {}

    def enabled(self):
        return self.config.settings.ffmpeg_file_jobs

    def require(self, principal):
        if not self.enabled():
            raise HTTPException(404, "FFmpeg file jobs are disabled")
        principal.require(JOBS)

    def limit(self, local):
        settings = self.config.settings
        return (settings.ffmpeg_lan_upload_mb if local else settings.ffmpeg_remote_upload_mb) * 1_000_000

    def deadline(self):
        return time.time() + self.config.settings.artifact_ttl_seconds

    def create_upload(self, body, principal, local):
        self.require(principal)
        if set(body) != {"format", "size"}:
            raise HTTPException(400, "Provide format and size")
        fmt, size = body["format"], body["size"]
        if not isinstance(fmt, str) or type(size) is not int or size < 1:
            raise HTTPException(400, "Invalid format or size")
        fmt = contract.DEMUXERS.get(fmt, fmt)
        if fmt not in contract.SOURCE_FORMATS:
            raise HTTPException(400, "Unsupported input format")
        if size > self.limit(local):
            raise HTTPException(413, f"Upload limit is {self.limit(local)} bytes")
        if len(self.uploads) >= self.config.settings.queue_limit:
            raise HTTPException(429, "Too many pending uploads")
        unreceived = sum(item.size - item.offset for item in self.uploads.values())
        self.media.input_directory.mkdir(parents=True, exist_ok=True)
        space = shutil.disk_usage(self.media.input_directory).free
        if size + unreceived > space:
            raise HTTPException(507, "Insufficient disk space for the staged uploads")
        directory = native.temporary_input_directory(self.media.input_directory)
        upload = Upload(uuid.uuid4().hex, principal.id, fmt, size, directory, self.deadline())
        try:
            upload.path.touch(exist_ok=False)
        except OSError as exc:
            directory.cleanup()
            raise HTTPException(507, "Could not stage an upload") from exc
        self.uploads[upload.id] = upload
        return upload

    def create_inline(self, body, principal, local):
        self.require(principal)
        encoded = body.get("data_base64")
        if not isinstance(encoded, str) or len(encoded) > ((INLINE_BYTES + 2) // 3) * 4:
            raise HTTPException(413, "For files over 8 MB, use HTTP upload chunks")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise HTTPException(400, "Invalid base64 file data") from exc
        if len(data) != body.get("size"):
            raise HTTPException(400, "Declared size differs from the decoded file length")
        if len(data) > INLINE_BYTES:
            raise HTTPException(413, "For files over 8 MB, use HTTP upload chunks")
        upload = self.create_upload({key: body[key] for key in ("format", "size")}, principal, local)
        try:
            upload.path.write_bytes(data)
        except OSError as exc:
            self.cancel_upload(upload)
            raise HTTPException(507, "Could not write upload to disk") from exc
        upload.offset = len(data)
        return upload

    def owned_upload(self, identifier, principal):
        self.require(principal)
        upload = self.uploads.get(identifier)
        if upload is None or upload.owner != principal.id or (not upload.busy and upload.expires <= time.time()):
            raise HTTPException(404, "Upload not found or expired")
        return upload

    async def append(self, upload, request, offset, local):
        if upload.size > self.limit(local):
            raise HTTPException(413, f"Upload limit is {self.limit(local)} bytes")
        if upload.busy or offset != upload.offset:
            raise HTTPException(409, f"Expected upload offset {upload.offset}")
        maximum = min(CHUNK_BYTES, upload.size - offset)
        length = request.headers.get("content-length")
        if length is not None and (not length.isdecimal() or len(length) > 10 or int(length) > maximum):
            raise HTTPException(413, f"Chunk limit is {maximum} bytes")
        upload.busy = True
        end = offset
        try:
            with upload.path.open("r+b") as output:
                output.seek(offset)
                try:
                    async with asyncio.timeout(240):
                        async for block in request.stream():
                            if end + len(block) > offset + maximum:
                                raise HTTPException(413, f"Chunk limit is {maximum} bytes")
                            output.write(block)
                            end += len(block)
                    if end == offset or (length is not None and end - offset != int(length)):
                        raise HTTPException(400, "Empty or incomplete chunk")
                except BaseException:
                    output.truncate(offset)
                    raise
            upload.offset = end
        except ClientDisconnect as exc:
            raise HTTPException(400, "Upload interrupted. Resume from the committed offset.") from exc
        except TimeoutError as exc:
            raise HTTPException(408, "Upload timed out. Resume from the committed offset.") from exc
        except OSError as exc:
            raise HTTPException(507, "Could not write upload to disk") from exc
        finally:
            upload.expires = self.deadline()
            upload.busy = False
        return upload.public()

    def cancel_upload(self, upload):
        if upload.busy:
            raise HTTPException(409, "Upload in progress")
        upload.directory.cleanup()
        self.uploads.pop(upload.id, None)

    def submit(self, body, principal, local):
        self.require(principal)
        self.media.check_capacity()
        inputs, outputs, device = body.get("inputs"), body.get("outputs"), body.get("device", "auto")
        if set(body) - {"inputs", "outputs", "device", "args"} or device not in ("auto", "gpu", "cpu"):
            raise HTTPException(400, "Invalid FFmpeg job fields")
        if (not isinstance(inputs, list) or not 1 <= len(inputs) <= contract.MAX_INPUTS
                or any(not isinstance(identifier, str) or not ID.fullmatch(identifier) for identifier in inputs)
                or len(set(inputs)) != len(inputs) or not isinstance(outputs, list)
                or not 1 <= len(outputs) <= contract.MAX_OUTPUTS):
            raise HTTPException(400, "Provide one to four uploads and one to four outputs")
        uploads = tuple(self.owned_upload(identifier, principal) for identifier in inputs)
        if any(upload.offset != upload.size or upload.busy for upload in uploads):
            raise HTTPException(409, "Finish uploading before queueing this job")
        if sum(upload.size for upload in uploads) > self.limit(local):
            raise HTTPException(413, f"Combined input limit is {self.limit(local)} bytes")
        names, formats = [], []
        for output in outputs:
            if (not isinstance(output, dict) or set(output) != {"filename", "format"}
                    or not isinstance(output["filename"], str) or not FILENAME.fullmatch(output["filename"])
                    or not isinstance(output["format"], str) or output["format"] not in MIME
                    or output["filename"].casefold() in names):
                raise HTTPException(400, "Each output needs a unique filename and supported format")
            names.append(output["filename"].casefold())
            formats.append(output["format"])
        try:
            declaration = contract.parse_job({
                "version": 2, "inputs": [{"format": item.format, "size": item.size} for item in uploads],
                "outputs": formats,
                "args": body.get("args", ["-i"] * len(inputs) + [contract.OUTPUT] * len(outputs)),
            })
            if any(group[0] == "-progress" for group in declaration.groups):
                raise ValueError("FFmpeg reports progress through the job status")
            args, mode = command_args(declaration, uploads, device)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        executable = resolve_executable(self.config)
        work = native.temporary_input_directory(self.media.input_directory)
        identifier = uuid.uuid4().hex
        assets = {}
        for index, output in enumerate(outputs, 1):
            key = str(index)
            assets[key] = Asset(key, output["filename"], output["format"], Path(work.name) / f"output-{key}.media")
        # Replace server-owned output markers with server-owned paths, after option validation.
        paths = iter(asset.path for asset in assets.values())
        args = [str(next(paths)) if arg is None else arg for arg in args]
        job = FileJob(identifier, principal.id, PROFILE.id, PROFILE.kind, JOBS, int(time.time()),
                      Path(work.name), uploads=uploads, assets=assets, work=work)
        for upload in uploads:
            del self.uploads[upload.id]
        self.media.jobs[identifier] = job
        job.task = asyncio.create_task(self.run(job, executable, args, mode), context=Context())
        return job

    async def run(self, job, executable, args, mode):
        status, started, execution = 200, time.monotonic(), None
        token = progress.current.set(job.trace)
        try:
            async with self.scheduler.slot(PROFILE, mode, allow_disabled=True):
                async with self.runtime.transcode_lock:
                    if self.scheduler.holds:
                        raise HTTPException(503, "Transcoding is temporarily paused")
                    await self.scheduler.make_room(PROFILE, mode)
                    execution = time.monotonic()
                    job.status = "running"
                    await run_process(executable, args)
                    if any(not asset.path.is_file() or not asset.path.stat().st_size for asset in job.assets.values()):
                        raise HTTPException(502, "FFmpeg produced an empty or missing file")
            job.status = "completed"
        except asyncio.CancelledError:
            status, job.status = 499, "cancelled"
        except (HTTPException, OSError, TimeoutError) as exc:
            status = exc.status_code if isinstance(exc, HTTPException) else 504 if isinstance(exc, TimeoutError) else 502
            job.status, job.error_status = "failed", status
            job.error = str(exc.detail) if isinstance(exc, HTTPException) else "FFmpeg process failed or timed out"
        finally:
            job.expires = self.deadline()
            with suppress(OSError):
                job.remove_inputs()
                if status >= 400:
                    job.remove_files()
            job.trace.finish(status)
            progress.current.reset(token)
            now = time.monotonic()
            self.runtime.monitoring.record(JOBS, PROFILE.id, status, now - started, owner=job.owner, kind=PROFILE.kind,
                                           device=mode, queue_seconds=execution - started if execution else None,
                                           execution_seconds=now - execution if execution else None)

    async def watch(self):
        while True:
            now = time.time()
            for item in tuple(self.uploads.values()):
                if not item.busy and item.expires <= now:
                    with suppress(OSError):
                        self.cancel_upload(item)
            await asyncio.sleep(1)

    async def close(self):
        for item in tuple(self.uploads.values()):
            with suppress(HTTPException, OSError):
                self.cancel_upload(item)

    def owned_job(self, identifier, principal):
        self.require(principal)
        job = self.media.owned(identifier, principal)
        if job.kind != PROFILE.kind:
            raise HTTPException(404, "FFmpeg job not found")
        return job

    def download(self, job, identifier, request):
        asset = job.assets.get(identifier)
        if job.status != "completed" or asset is None:
            raise HTTPException(404, "Asset has expired, been downloaded or is unavailable")
        if request.headers.get("range"):
            raise HTTPException(416, "Download the complete asset without a Range header")
        if identifier in job.sending:
            raise HTTPException(409, "Asset is being downloaded")
        job.sending.add(identifier)
        request.scope["ibox_ffmpeg_asset"] = (job, asset)
        return FileResponse(asset.path, media_type=MIME[asset.format], filename=asset.filename,
                            headers={"Cache-Control": "no-store", "Accept-Ranges": "none"})


def command_args(declaration, uploads, device):
    args, output_options = [], []
    source_iter = iter(uploads)
    target_iter = iter(declaration.targets)
    use_gpu = any(gpu_option(*group) for group in declaration.groups if len(group) == 2)
    if device == "cpu" and use_gpu:
        raise ValueError("CUDA options require auto or gpu mode")
    video_input = any(item.format not in {"wav", "flac", "mp3", "aac", "ogg", "srt", "ass", "s16le", "f32le"}
                      for item in uploads)
    for group in declaration.groups:
        if group == ("-i",):
            upload = next(source_iter)
            args.extend(["-protocol_whitelist", "file", "-f", upload.format, "-i", str(upload.path)])
            output_options.clear()
        elif group == (contract.OUTPUT,):
            target = next(target_iter)
            explicit_video = any(re.sub(r":\d+$", "", flag) in {"-vn", "-c", "-c:v", "-codec", "-codec:v", "-vcodec"}
                                 for flag in output_options)
            if device != "cpu" and video_input and target in GPU_FORMATS and not explicit_video:
                args.extend(["-c:v", "h264_nvenc"])
                use_gpu = True
            if target in {"mov", "mp4"}:
                args.extend(["-movflags", "+faststart"])
            args.extend(["-f", target, None])
            output_options.clear()
        else:
            args.extend(group)
            output_options.append(group[0])
    return args, "gpu" if use_gpu or device == "gpu" else "cpu"


def gpu_option(flag, value):
    flag = re.sub(r":\d+$", "", flag)
    if flag in contract.CODEC_OPTIONS:
        return value.endswith("_nvenc")
    if flag in {"-hwaccel", "-hwaccel_output_format"}:
        return value in {"cuda", "auto", "d3d11va"}
    return flag in contract.FILTER_OPTIONS and "cuda" in value


async def run_process(executable, args):
    env = {key: value for key, value in os.environ.items() if key.casefold() != "ffreport"}
    progress.stage("transcoding")
    process = await asyncio.create_subprocess_exec(
        str(executable), "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", *args,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        async with asyncio.timeout(PROFILE.timeout_seconds):
            async for line in process.stdout:
                if line.startswith(b"out_time_us=") and line[12:].strip().isdigit():
                    progress.stage("transcoding", processed_seconds=int(line[12:]) / 1_000_000)
            code = await process.wait()
        if code:
            raise HTTPException(502, f"FFmpeg exited with code {code}. Check input formats, codecs and options.")
    finally:
        await stop_process(process)


def attach(api, json_object):
    app = api.app
    service = api.runtime.ffmpeg_jobs
    app.add_middleware(DownloadLifecycle)

    def local(request):
        return local_request(request, api.strict)

    @app.get(UPLOADS)
    async def upload_policy(request: Request):
        service.require(api.principal(request))
        return {"max_input_bytes": service.limit(local(request)), "max_chunk_bytes": CHUNK_BYTES,
                "output_formats": sorted(MIME)}

    @app.post(UPLOADS, status_code=201)
    async def upload_create(request: Request):
        principal = api.principal(request)
        service.require(principal)
        body = await json_object(request, api.config)
        return service.create_upload(body, principal, local(request)).public()

    @app.get(UPLOADS + "/{identifier}")
    async def upload_status(identifier: str, request: Request):
        return service.owned_upload(identifier, api.principal(request)).public()

    @app.put(UPLOADS + "/{identifier}")
    async def upload_chunk(identifier: str, offset: int, request: Request):
        upload = service.owned_upload(identifier, api.principal(request))
        return await service.append(upload, request, offset, local(request))

    @app.delete(UPLOADS + "/{identifier}", status_code=204)
    async def upload_cancel(identifier: str, request: Request):
        service.cancel_upload(service.owned_upload(identifier, api.principal(request)))

    @app.post(JOBS, status_code=202)
    async def job_create(request: Request):
        principal = api.principal(request)
        service.require(principal)
        body = await json_object(request, api.config)
        return service.submit(body, principal, local(request)).public()

    @app.get(JOBS + "/{identifier}")
    async def job_status(identifier: str, request: Request):
        return service.owned_job(identifier, api.principal(request)).public()

    @app.delete(JOBS + "/{identifier}")
    async def job_cancel(identifier: str, request: Request):
        job = service.owned_job(identifier, api.principal(request))
        await api.media.cancel(job)
        return job.public()

    @app.get(JOBS + "/{identifier}/assets/{asset}")
    async def job_asset(identifier: str, asset: str, request: Request):
        return service.download(service.owned_job(identifier, api.principal(request)), asset, request)
