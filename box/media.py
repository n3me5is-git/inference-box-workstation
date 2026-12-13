import asyncio
import base64
import json
import re
import shutil
import stat
import time
import uuid
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import HTTPException

from . import audio_separation, image_server, native, progress
from .image_sizes import image_size_plan, resize_png

ARTIFACT = re.compile(r"([a-f0-9]{32})(?:\.(?:vocals|instrumental|speaker_1|speaker_2|clean))?\.(png|wav|zip)")


@dataclass
class MediaJob:
    id: str
    owner: str
    model: str
    kind: str
    endpoint: str
    created: int
    file: Path
    status: str = "queued"
    task: asyncio.Task | None = None
    expires: float = 0
    error: str | None = None
    error_status: int | None = None
    selector: str | None = None
    lyrics_lrc_base64: str | None = None
    output_image_size: tuple[int, int] | None = None
    audio_stems: tuple[str, ...] = ()
    audio_result_format: str = "zip"
    audio_input: TemporaryDirectory | None = None
    trace: progress.Progress = field(default_factory=progress.Progress)

    def public(self):
        data = {"id": self.id, "queue_id": self.id, "object": "media.job", "model": self.selector or self.model,
                "status": self.status, "created_at": self.created}
        if self.status in {"queued", "running"}:
            data["progress"] = self.trace.snapshot()
        if self.expires:
            data["expires_at"] = int(self.expires)
        if self.status == "completed":
            data["result"] = {"url": f"/v1/artifacts/{self.id}", "mime_type": self.mime_type}
            if self.audio_stems:
                data["result"]["stems"] = list(self.audio_stems)
            if self.audio_result_format == "files":
                data["result"] = {"stems": list(self.audio_stems), "files": [
                    {"stem": stem, "mime_type": "audio/wav", "url": f"/v1/artifacts/{self.id}/{stem}"}
                    for stem in self.audio_stems
                ]}
            if self.lyrics_lrc_base64:
                data["result"]["lyrics_lrc_base64"] = self.lyrics_lrc_base64
        if self.error:
            data["error"] = self.error
            data["error_status"] = self.error_status
        return data

    @property
    def mime_type(self):
        if self.audio_result_format == "zip" and len(self.audio_stems) > 1:
            return "application/zip"
        return "image/png" if self.kind == "image" else "audio/wav"

    def stem_file(self, stem):
        if self.audio_result_format != "files" or stem not in self.audio_stems:
            raise HTTPException(404, "Audio stem unavailable")
        return self.file if stem == self.audio_stems[0] else self.file.with_suffix(f".{stem}.wav")

    def remove_files(self):
        if self.audio_result_format == "files":
            for stem in self.audio_stems:
                self.stem_file(stem).unlink(missing_ok=True)
        else:
            self.file.unlink(missing_ok=True)


def bounded_number(value, name, minimum, maximum, integer=False):
    allowed = (int,) if integer else (int, float)
    if type(value) not in allowed or not minimum <= value <= maximum:
        raise HTTPException(400, f"{name} must be between {minimum} and {maximum}")
    return value


def text_input(body, name, limit):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise HTTPException(400, f"Invalid {name}")
    return value


class MediaQueue:
    def __init__(self, config, scheduler, client, monitoring):
        self.config = config
        self.scheduler = scheduler
        self.client = client
        self.monitoring = monitoring
        self.directory = config.base / "artifacts"
        self.input_directory = config.state / "uploads"
        self.jobs = {}

    async def submit_audio(self, profile, mode, principal, endpoint, params, source, selector):
        stems, result_format = audio_separation.selection(profile, params)
        input_format = audio_separation.audio_format(source.read(12))
        source.seek(0)
        directory = native.temporary_input_directory(self.input_directory)
        path = Path(directory.name) / f"source.{input_format}"

        def copy_audio():
            with path.open("xb") as target:
                shutil.copyfileobj(source, target, 2**20)

        copy = asyncio.create_task(asyncio.to_thread(copy_audio))
        try:
            await asyncio.shield(copy)
            return self.submit(profile, mode, principal, endpoint, {}, selector=selector,
                               audio_stems=stems, audio_result_format=result_format,
                               audio_input=directory, input_path=path)
        except BaseException:
            await asyncio.gather(copy, return_exceptions=True)
            directory.cleanup()
            raise

    def check_capacity(self):
        if self.scheduler.holds:
            raise HTTPException(503, "Inference is temporarily paused", headers={"Retry-After": "15"})
        if sum(job.status in {"queued", "running"} for job in self.jobs.values()) >= self.config.settings.queue_limit:
            raise HTTPException(429, "Media queue is full")

    def submit(self, profile, mode, principal, endpoint, body, *, selector=None, attachments=None, controls=None,
               audio_stems=(), audio_result_format="zip", audio_input=None, input_path=None):
        self.check_capacity()
        kind = profile.kind
        minimum_seed = -1 if endpoint == native.NATIVE else 0
        data = {"seed": bounded_number(body.get("seed", 42), "seed", minimum_seed, 2147483647, True)}
        final_size = None
        if kind == "image":
            data["prompt"] = text_input(body, "prompt", 6000)
            limits = native.image_limits(profile)
            (width, height), final_size = image_size_plan(
                limits, body.get("size"), body.get("aspect_ratio"), compatible=endpoint.startswith("/v1/images/"))
            if body.get("n", 1) != 1:
                raise HTTPException(400, "Submit one image per request")
            data.update(width=width, height=height)
        elif kind == "tts":
            data["prompt"] = text_input(body, "input", 2200)
            if body.get("speed", 1) != 1:
                raise HTTPException(400, "This voice profile uses its native speaking rate")
        elif kind == "music":
            data["prompt"] = text_input(body, "prompt" if "prompt" in body else "caption", 2000)
            data["duration"] = bounded_number(body.get("duration", 30), "duration", 5, 120)
            lyrics = body.get("lyrics", "")
            if not isinstance(lyrics, str) or len(lyrics) > 4000:
                raise HTTPException(400, "Invalid lyrics")
            data["lyrics"] = lyrics
        elif kind == "audio-separation" and audio_stems and input_path:
            data = {"source_audio": str(input_path), "audio_stems": ",".join(audio_stems),
                    "audio_result_format": audio_result_format}
        else:
            raise HTTPException(400, "Not a media model")
        extension = "png" if kind == "image" else "wav"
        if audio_result_format == "zip" and len(audio_stems) > 1:
            extension = "zip"
        identifier = uuid.uuid4().hex
        self.directory.mkdir(parents=True, exist_ok=True)
        job = MediaJob(identifier, principal.id, profile.id, kind, endpoint, int(time.time()),
                       self.directory / f"{identifier}.{extension}", selector=selector, output_image_size=final_size,
                       audio_stems=audio_stems, audio_result_format=audio_result_format, audio_input=audio_input)
        self.jobs[identifier] = job
        job.task = asyncio.create_task(self.run(job, profile, mode, data, attachments or {}, controls or {}), context=Context())
        return job

    async def run(self, job, profile, mode, data, attachments, controls):
        start = time.monotonic()
        status = 200
        execution_started = None
        token = progress.current.set(job.trace)
        try:
            async with self.scheduler.slot(profile, mode):
                execution_started = time.monotonic()
                job.status = "running"
                if profile.adapter == "music":
                    try:
                        worker = await self.scheduler.server(profile, mode)
                        progress.stage("inference")
                        audio = await asyncio.wait_for(self.music(worker.url, job.model, data, controls, attachments, job), profile.timeout_seconds)
                        if not audio.startswith(b"RIFF"):
                            raise HTTPException(502, "Music backend did not return WAV")
                        job.file.write_bytes(audio)
                    except BaseException:
                        await self.scheduler.unload(mode)
                        raise
                    if profile.id != "stable-audio-3":
                        # The asynchronous HOT-Step routes keep jobs and results in memory until eviction.
                        await self.scheduler.unload(mode)
                else:
                    await self.render(job, profile, mode, data, attachments)
            if job.output_image_size:
                resize = asyncio.create_task(asyncio.to_thread(resize_png, job.file, job.output_image_size))
                try:
                    await asyncio.shield(resize)
                except asyncio.CancelledError:
                    await asyncio.gather(resize, return_exceptions=True)
                    raise
            job.status = "completed"
        except asyncio.CancelledError:
            job.status = "cancelled"
            status = 499
        except HTTPException as error:
            job.status = "failed"
            job.error = str(error.detail)
            status = error.status_code
            job.error_status = status
        except (OSError, ValueError, KeyError, httpx.HTTPError, TimeoutError):
            job.status = "failed"
            job.error = "Media generation failed"
            status = 502
            job.error_status = status
        finally:
            self.remove_audio_input(job)
            job.trace.finish(status)
            progress.current.reset(token)
            if job.status != "completed":
                job.remove_files()
            job.expires = time.time() + self.config.settings.artifact_ttl_seconds
            now = time.monotonic()
            self.monitoring.record(job.endpoint, job.model, status, now - start, owner=job.owner, kind=job.kind,
                                   device=mode, queue_seconds=execution_started - start if execution_started else None,
                                   execution_seconds=now - execution_started if execution_started else None)

    async def render(self, job, profile, mode, data, attachments):
        if profile.kind == "image" and self.config.settings.idle_seconds:
            prepared = image_server.request(self.config, profile, data, attachments)
            if prepared is not None:
                server_profile, route, payload = prepared
                try:
                    worker = await self.scheduler.server(server_profile, mode)
                except HTTPException as error:
                    if error.status_code not in {503, 504}:
                        raise
                else:
                    progress.stage("inference")
                    try:
                        response = await asyncio.wait_for(self.client.post(worker.url + route, json=payload, timeout=None),
                                                          timeout=profile.timeout_seconds)
                        response.raise_for_status()
                        images = response.json().get("images")
                        if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], str):
                            raise HTTPException(502, "Image backend did not return an image")
                        png = base64.b64decode(images[0], validate=True)
                        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                            raise HTTPException(502, "Image backend did not return PNG")
                        job.file.write_bytes(png)
                    except BaseException:
                        await self.scheduler.unload(mode)
                        raise
                    return
        if attachments:
            with native.temporary_files(attachments, self.input_directory) as files:
                extra = [argument for (flag, _), path in files.items() for argument in (flag, path)]
                configured = profile.model_copy(update={"command": profile.command + extra})
                await self.scheduler.run_file(configured, mode, job.file, **data)
        else:
            await self.scheduler.run_file(profile, mode, job.file, **data)

    async def music(self, url, model, data, controls, attachments, job):
        async def send(method, path, **kwargs):
            reply = await self.client.request(method, url + path, timeout=None, **kwargs)
            reply.raise_for_status()
            return reply

        async def wait(path, task):
            while True:
                info = (await send("GET", path, params={"id": task})).json()
                state = info.get("status")
                if state in {"done", "completed"}:
                    return
                if state in {"failed", "error", "cancelled"}:
                    raise HTTPException(502, "Music engine could not complete its job")
                await asyncio.sleep(.6)

        caption, duration, seed = data["prompt"], data["duration"], data["seed"]
        if model == "stable-audio-3":
            from tokenizers import Tokenizer
            tokenizer_file = self.config.root / "Models/Music/onnx/sa3/tokenizer.json"
            tokenizer = Tokenizer.from_file(str(tokenizer_file))
            tokenizer.enable_truncation(max_length=256)
            ids = tokenizer.encode(caption, add_special_tokens=True).ids
            padded = ids + [tokenizer.token_to_id("<pad>") or 0] * (256 - len(ids))
            params = {"tokens": ",".join(map(str, padded)), "n_tokens": len(ids),
                      "duration": duration, "steps": 8, "seed": seed, **controls.get("engine_options", {})}
            if source := attachments.get("source_audio"):
                params.pop("duration")
                return (await send("POST", "/sa3-refine", params=params, content=source[1],
                                   headers={"Content-Type": "audio/wav"})).content
            refine_only = {"strength", "rms_match", "env_match", "mix", "band_blend", "band_freq", "band_width", "out_sr"}
            if refine_only & params.keys():
                raise HTTPException(400, "Refinement options require source_audio")
            return (await send("POST", "/sa3-synth", params=params)).content
        common = {"caption": caption, "lyrics": data["lyrics"], "duration": duration, "seed": seed}
        if model == "ace-step-1.5":
            common.update(lyrics=data["lyrics"] or "[Instrumental]", lm_seed=seed, inference_steps=8,
                          lm_model="acestep-5Hz-lm-1.7B-Q8_0.gguf",
                          synth_model="acestep-v15-turbo-Q4_K_M.gguf", vae="vae-BF16.gguf")
            common.update(controls.get("engine_options", {}))
            if not attachments:
                plan = (await send("POST", "/lm", json={**common, **controls.get("plan_options", {})})).json()["id"]
                await wait("/job", plan)
                planned = (await send("GET", "/job", params={"id": plan, "result": 1})).json()
                common["audio_codes"] = (planned[0] if isinstance(planned, list) else planned)["audio_codes"]
            synth = {**common, **controls.get("synth_options", {})}
            if attachments:
                parts = {"request": (None, json.dumps(synth))}
                fields = {"source_audio": "audio", "reference_audio": "ref_audio"}
                parts.update({fields[key]: ("sample.wav", data[1], "audio/wav") for key, data in attachments.items()})
                reply = await send("POST", "/synth", params={"format": "wav16"}, files=parts)
            else:
                reply = await send("POST", "/synth", params={"format": "wav16"}, json=synth)
            task = reply.json()["id"]
            await wait("/job", task)
            result = await send("GET", "/job", params={"id": task, "result": 1})
        else:
            common.update(takes=1, lm_kv_q8=True)
            common.update(controls.get("engine_options", {}))
            with native.temporary_files(attachments, self.input_directory) as files:
                if source := files.get("source_audio"):
                    common["a2a_source"] = source
                task = (await send("POST", "/mm3/synth", json=common)).json()["id"]
                await wait("/mm3/job", task)
                result = await send("GET", "/job", params={"id": task, "result": 1})
        if lrc := result.headers.get("X-LRC-Text"):
            job.lyrics_lrc_base64 = lrc
        return result.content

    def owned(self, identifier, principal):
        job = self.jobs.get(identifier)
        if not job or job.owner != principal.id or (job.expires and job.expires <= time.time()):
            raise HTTPException(404, "Job not found or expired")
        principal.require(job.endpoint, None if job.kind == "ffmpeg" else job.model, selector=job.selector)
        return job

    async def complete(self, job):
        await job.task
        if job.status != "completed":
            raise HTTPException(502 if job.status == "failed" else 409, job.error or "Job cancelled")
        return job.file

    async def cancel(self, job):
        if getattr(job, "sending", None):
            raise HTTPException(409, "Stop downloading the asset before cancelling this job")
        if job.task and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        self.remove_audio_input(job)
        job.remove_files()
        job.status = "cancelled"
        job.expires = time.time() + self.config.settings.artifact_ttl_seconds

    @staticmethod
    def remove_audio_input(job):
        if job.audio_input:
            job.audio_input.cleanup()
            job.audio_input = None

    def remove_expired_orphans(self, now):
        if self.directory.is_dir():
            for entry in self.directory.iterdir():
                match = ARTIFACT.fullmatch(entry.name)
                if not match or match[1] in self.jobs:
                    continue
                try:
                    info = entry.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime + self.config.settings.artifact_ttl_seconds <= now:
                        entry.unlink(missing_ok=True)
                except OSError:
                    continue

    def abandoned_inputs(self):
        if not self.input_directory.is_dir():
            return []
        stale = []
        for path in self.input_directory.glob("inference-box-input-*"):
            try:
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) &
                                                      stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    stale.append(path)
            except OSError:
                continue
        return stale

    def reap_abandoned_inputs(self, stale):
        pending = []
        for path in stale:
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
            except OSError:
                pending.append(path)
        return pending

    async def watch(self, stale_inputs=()):
        next_cleanup = 0.0
        while True:
            now = time.time()
            if now >= next_cleanup:
                stale_inputs = await asyncio.to_thread(self.reap_abandoned_inputs, stale_inputs)
                await asyncio.to_thread(self.remove_expired_orphans, now)
                next_cleanup = now + 15
            for identifier, job in tuple(self.jobs.items()):
                if job.expires and job.expires <= now:
                    try:
                        job.remove_files()
                    except PermissionError:
                        continue
                    del self.jobs[identifier]
            await asyncio.sleep(1)

    async def close(self):
        for job in tuple(self.jobs.values()):
            if not getattr(job, "sending", None):
                await self.cancel(job)
