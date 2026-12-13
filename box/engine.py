import asyncio
import os
import socket
import subprocess
import time
from contextlib import asynccontextmanager, suppress
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path

import httpx
import psutil
from anyio import CancelScope
from fastapi import HTTPException

from .config import atomic_json
from .expert_profiles import ExpertProfiles, supported as supports_expert_profiles
from . import gaming, progress

@dataclass
class Worker:
    profile: object
    process: asyncio.subprocess.Process
    port: int
    expires: float = 0
    trace: progress.Progress | None = None
    reader: asyncio.Task | None = None
    expert_snapshot: Path | None = None
    expert_options: tuple = (None, False)
    descendants: tuple[psutil.Process, ...] = ()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


def local_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def expand_config(value, settings):
    if isinstance(value, dict):
        return {key: expand_config(item, settings) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_config(item, settings) for item in value]
    return value.format_map(settings) if isinstance(value, str) else value


def child_processes(pid):
    with suppress(psutil.Error):
        return psutil.Process(pid).children(recursive=True)
    return []


def stop_children(children):
    for child in reversed(children):
        with suppress(psutil.Error):
            child.terminate()
    _, alive = psutil.wait_procs(children, timeout=1)
    for child in alive:
        with suppress(psutil.Error):
            child.kill()
    if alive:
        psutil.wait_procs(alive, timeout=2)


async def stop_process(process, descendants=()):
    closing = asyncio.create_task(_stop_process(process, descendants))
    try:
        await asyncio.shield(closing)
    except asyncio.CancelledError:
        # A disconnected request must finish releasing its engine before the GPU slot passes on.
        with CancelScope(shield=True):
            await closing
        raise


async def _stop_process(process, descendants):
    children = list(descendants)
    if process.returncode is None:
        children.extend(await asyncio.to_thread(child_processes, process.pid))
        with suppress(ProcessLookupError, PermissionError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 4)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError, PermissionError):
                process.kill()
            await process.wait()
    if children:
        await asyncio.to_thread(stop_children, list(dict.fromkeys(children)))


class Scheduler:
    """Run one request per device and retain idle GPU workers that fit."""

    def __init__(self, config, client, monitoring=None):
        self.config = config
        self.client = client
        self.condition = asyncio.Condition()
        self.waiters = {"cpu": [], "gpu": []}
        self.active = {}
        self.workers = {}
        self.gpu_idle = []
        self.monitoring = monitoring
        self.sequence = 0
        self.holds = set()
        self.steam_gpu_games = {}
        self.refresh = None
        self.experts = ExpertProfiles(config.state) if hasattr(config, "state") else None

    def mode(self, profile, requested, items):
        if requested != "auto":
            if requested not in profile.modes:
                raise HTTPException(400, "Device is not supported by this model")
            return requested
        if len(profile.modes) == 1:
            return profile.modes[0]
        if self.holds:
            return "cpu" if "cpu" in profile.modes else profile.modes[0]
        if profile.kind == "embeddings" and "cpu" in profile.modes:
            warm = any(worker.profile == profile for worker in self.gpu_workers())
            occupied = bool(self.gpu_workers())
            memory = self.monitoring.resources if self.monitoring else {}
            can_share = self.config.settings.gpu_resident_limit > 1 and self.headroom(memory, profile)
            if items < 8 or "gpu" in self.active or (occupied and not warm and not can_share):
                return "cpu"
        return "gpu" if "gpu" in profile.modes else profile.modes[0]

    @asynccontextmanager
    async def slot(self, profile, mode, *, allow_disabled=False):
        async with self.condition:
            if self.holds:
                raise HTTPException(503, "Inference is temporarily paused", headers={"Retry-After": "15"})
            if sum(map(len, self.waiters.values())) >= self.config.settings.queue_limit:
                raise HTTPException(429, "Inference queue is full", headers={"Retry-After": "5"})
            self.sequence += 1
            ticket = (-self.config.priority(profile), self.sequence)
            waiting = self.waiters[mode]
            waiting.append(ticket)
            if (trace := progress.current.get()) is not None:
                trace.device, trace.model = mode, profile.id
                trace.set("queued")
                trace.position = lambda: 1 + sum(other < ticket for other in waiting) if ticket in waiting else None
            try:
                await self.condition.wait_for(lambda: self.holds or (
                    mode not in self.active and ticket == min(waiting)
                ))
                if self.holds:
                    raise HTTPException(503, "Inference is temporarily paused", headers={"Retry-After": "15"})
                if not allow_disabled and not self.config.enabled(profile):
                    raise HTTPException(404, "Model disabled while queued")
                self.active[mode] = (profile.id, asyncio.current_task())
            finally:
                waiting.remove(ticket)
                self.condition.notify_all()
        try:
            yield
        finally:
            try:
                worker = self.workers.get(mode)
                if worker and worker.profile.id == profile.id:
                    worker.expires = time.monotonic() + self.config.settings.idle_seconds
                    if self.holds or not self.config.settings.idle_seconds:
                        await self.unload(mode)
                if mode == "gpu" and self.holds:
                    await self.unload_gpu()
            finally:
                async with self.condition:
                    self.active.pop(mode, None)
                    self.condition.notify_all()

    async def unload(self, mode):
        worker = self.workers.pop(mode, None)
        if worker:
            await self.stop_worker(worker)

    @staticmethod
    async def stop_worker(worker):
        try:
            await stop_process(worker.process, worker.descendants)
        finally:
            if worker.reader:
                worker.reader.cancel()
                await asyncio.gather(worker.reader, return_exceptions=True)
            if worker.expert_snapshot:
                worker.expert_snapshot.unlink(missing_ok=True)
                with suppress(OSError):
                    worker.expert_snapshot.parent.rmdir()

    def gpu_workers(self):
        current = self.workers.get("gpu")
        return ([current] if current else []) + self.gpu_idle

    def headroom(self, resources, profile=None):
        settings = self.config.settings
        gpus = resources.get("gpus", [])
        if len(gpus) != 1 or time.time() - resources.get("at", 0) > 8:
            return False
        gpu = gpus[0]
        ram = resources.get("ram", {})
        vram_free = gpu["total_mib"] - gpu["used_mib"]
        ram_free = (ram.get("total_bytes", 0) - ram.get("used_bytes", 0)) // (1 << 20)
        vram_need = settings.gpu_reserve_mib
        ram_need = settings.ram_reserve_mib
        if profile is not None:
            estimate = profile.gpu_memory
            if not estimate or (estimate.max_context and (profile.context or 0) > estimate.max_context):
                return False
            vram_need += estimate.vram_mib
            ram_need += estimate.ram_mib
        return vram_free >= vram_need and ram_free >= ram_need

    async def evict_gpu(self, worker):
        if self.workers.get("gpu") is worker:
            await self.unload("gpu")
        else:
            self.gpu_idle.remove(worker)
            await self.stop_worker(worker)

    async def unload_gpu(self):
        for worker in self.gpu_workers():
            await self.evict_gpu(worker)

    def park_gpu(self):
        worker = self.workers.pop("gpu", None)
        if worker:
            self.gpu_idle.append(worker)

    async def make_room(self, profile, mode):
        if mode != "gpu":
            if mode in self.workers:
                progress.stage("unloading")
                await self.unload(mode)
            return
        residents = self.gpu_workers()
        if not residents:
            return
        limit = self.config.settings.gpu_resident_limit
        if limit == 1 or not self.monitoring or not profile.gpu_memory:
            progress.stage("unloading")
            await self.unload_gpu()
            return
        if profile.uses_strata:
            for worker in self.gpu_workers():
                if worker.profile.uses_strata:
                    progress.stage("unloading")
                    await self.evict_gpu(worker)
                    residents.remove(worker)
            if not residents:
                return
        resources = await self.monitoring.sample()
        while residents and (len(residents) >= limit or not self.headroom(resources, profile)):
            progress.stage("unloading")
            victim = min(residents, key=lambda worker: worker.expires)
            await self.evict_gpu(victim)
            residents.remove(victim)
            if residents:
                resources = await self.monitoring.sample()
        self.park_gpu()

    async def activate_parked_gpu(self, profile):
        for worker in self.gpu_idle:
            if (worker.profile != profile or worker.process.returncode is not None or worker.expires <= time.monotonic()
                    or (self.experts and worker.expert_options != self.experts.current(profile))):
                continue
            self.gpu_idle.remove(worker)
            self.park_gpu()
            self.workers["gpu"] = worker
            await self.keep_selected_gpu()
            return worker
        return None

    async def keep_selected_gpu(self):
        if self.gpu_idle and self.monitoring and not self.headroom(self.monitoring.resources):
            await self.monitoring.sample()
        await self.trim_idle_gpu()

    async def launch(self, profile, mode, *, capture=False, expert_options=(None, False),
                     expert_snapshot=None, **values):
        substitutions = self.config.replacements(**values)
        if profile.engine_config is not None:
            path = self.config.state / "engine-config" / f"{profile.id}-{mode}.json"
            engine_config = expand_config(profile.engine_config, substitutions)
            if self.experts and supports_expert_profiles(profile):
                self.experts.configure(profile, engine_config, expert_options[0], expert_snapshot)
            atomic_json(path, engine_config)
            substitutions["engine_config"] = str(path)
        command = [segment.format_map(substitutions)
                   for segment in profile.command + profile.mode_args.get(mode, [])]
        working = Path(profile.cwd.format_map(substitutions)) if profile.cwd else Path(command[0]).parent
        env = os.environ.copy()
        for key, value in profile.env.items():
            resolved = value.format_map(substitutions)
            env[key] = resolved + os.pathsep + env["PATH"] if key == "PATH" else resolved
        try:
            launching = asyncio.create_task(asyncio.create_subprocess_exec(
                *command, cwd=working, env=env, stdin=subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=asyncio.subprocess.STDOUT if capture else subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ))
            try:
                return await asyncio.shield(launching)
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    await stop_process(await launching)
                raise
        except OSError as exc:
            raise HTTPException(503, f"Could not start engine for {profile.id}") from exc

    async def server(self, profile, mode):
        worker = self.workers.get(mode)
        if (worker and worker.profile == profile and worker.process.returncode is None and
                (not worker.expires or worker.expires > time.monotonic()) and
                (not self.experts or worker.expert_options == self.experts.current(profile))):
            if mode == "gpu" and self.gpu_idle:
                await self.keep_selected_gpu()
            return worker
        if mode == "gpu" and (parked := await self.activate_parked_gpu(profile)):
            return parked
        await self.make_room(profile, mode)
        try:
            return await self.start_server(profile, mode)
        except HTTPException as error:
            if mode != "gpu" or error.status_code != 503 or not self.gpu_idle or self.holds:
                raise
            progress.stage("unloading")
            await self.unload_gpu()
            return await self.start_server(profile, mode)

    async def start_server(self, profile, mode):
        progress.stage("loading")
        port = local_port()
        capture = profile.adapter == "http" and any("llama-server" in item.lower() for item in profile.command[:1])
        options = self.experts.current(profile) if self.experts else (None, False)
        snapshot = self.experts.snapshot_path() if options[1] else None
        worker = Worker(profile, await self.launch(profile, mode, port=port, capture=capture,
                                                  expert_options=options, expert_snapshot=snapshot), port,
                        expert_snapshot=snapshot, expert_options=options)
        if capture:
            worker.reader = asyncio.create_task(self.read_progress(worker), context=Context())
        elif profile.uses_strata:
            worker.reader = asyncio.create_task(self.read_strata_progress(worker), context=Context())
        self.workers[mode] = worker
        try:
            deadline = time.monotonic() + profile.startup_seconds
            while time.monotonic() < deadline:
                if worker.process.returncode is not None:
                    raise HTTPException(503, f"Engine for {profile.id} exited ({worker.process.returncode})")
                try:
                    response = await self.client.get(worker.url + profile.health, timeout=1)
                    if response.is_success:
                        # Keep handles to engines launched by a wrapper that may exit first.
                        worker.descendants = tuple(await asyncio.to_thread(child_processes, worker.process.pid))
                        return worker
                except httpx.RequestError:
                    pass
                await asyncio.sleep(.2)
            raise HTTPException(504, f"Engine for {profile.id} did not become ready")
        except BaseException:
            await self.unload(mode)
            raise

    @staticmethod
    async def read_progress(worker):
        buffer = b""
        while chunk := await worker.process.stdout.read(4096):
            lines = (buffer + chunk).split(b"\n")
            buffer = lines.pop()[-4096:]
            for line in lines:
                progress.engine_line(worker.trace, line)

    async def read_strata_progress(self, worker):
        while worker.process.returncode is None:
            trace = worker.trace
            if trace is not None and trace.phase in {"inference", "prefill", "generation"}:
                try:
                    response = await self.client.get(worker.url + "/metrics", timeout=.6)
                    if response.is_success and worker.trace is trace:
                        payload = response.json()
                        if isinstance(payload, dict):
                            progress.strata_event(trace, payload.get("live"))
                except (httpx.RequestError, ValueError):
                    pass
            await asyncio.sleep(.75)

    def live(self):
        return {device: worker.trace.snapshot() for device, worker in self.workers.items()
                if worker.trace is not None and worker.trace.finished is None}

    async def run_file(self, profile, mode, output, **values):
        await self.make_room(profile, mode)
        progress.stage("engine_running")
        process = await self.launch(profile, mode, output=str(output), **values)
        try:
            code = await asyncio.wait_for(process.wait(), profile.timeout_seconds)
            if code or not output.is_file() or not output.stat().st_size:
                raise HTTPException(502, f"Engine did not produce output ({code})")
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "Generation timed out") from exc
        finally:
            await stop_process(process)

    async def hold(self, reason, enabled):
        async with self.condition:
            if enabled:
                self.holds.add(reason)
                if "gpu" not in self.active:
                    await self.unload_gpu()
                for mode in tuple(self.workers):
                    if mode not in self.active:
                        await self.unload(mode)
            else:
                self.holds.discard(reason)
            self.condition.notify_all()

    async def watch(self):
        while True:
            games = {name.casefold() for name in self.config.settings.pause_processes}
            found = False
            if games:
                found = await asyncio.to_thread(process_running, games)
            if found != ("process" in self.holds):
                await self.hold("process", found)
            games = await asyncio.to_thread(gaming.steam_games) if self.config.settings.pause_steam_gpu else {}
            self.steam_gpu_games = {pid: born for pid, born in self.steam_gpu_games.items() if games.get(pid) == born and pid in games}
            new_games = {pid: born for pid, born in games.items() if pid not in self.steam_gpu_games}
            if new_games:
                self.steam_gpu_games.update(await asyncio.to_thread(gaming.busy_gpu_games, new_games))
            if bool(self.steam_gpu_games) != ("steam-gpu" in self.holds):
                await self.hold("steam-gpu", bool(self.steam_gpu_games))
            async with self.condition:
                for mode, worker in tuple(self.workers.items()):
                    if mode not in self.active and (worker.expires <= time.monotonic()
                                                  or not self.config.enabled(worker.profile)):
                        await self.unload(mode)
                if "gpu" not in self.active:
                    await self.trim_idle_gpu()
            await asyncio.sleep(2)

    async def trim_idle_gpu(self):
        for worker in list(self.gpu_idle):
            if (worker.expires <= time.monotonic() or worker.process.returncode is not None
                    or not self.config.enabled(worker.profile)):
                await self.evict_gpu(worker)
        settings = self.config.settings
        while self.gpu_idle:
            resources = self.monitoring.resources if self.monitoring else {}
            if len(self.gpu_workers()) <= settings.gpu_resident_limit and self.headroom(resources):
                break
            await self.evict_gpu(min(self.gpu_idle, key=lambda worker: worker.expires))
            if self.monitoring and self.gpu_idle:
                await self.monitoring.sample()

    def status(self):
        return {"paused": sorted(self.holds), "queues": {k: len(v) for k, v in self.waiters.items()},
                "active": {k: v[0] for k, v in self.active.items()},
                "live": self.live(),
                "loaded": {k: v.profile.id for k, v in self.workers.items()},
                "resident": {"gpu": [worker.profile.id for worker in self.gpu_workers()],
                             "cpu": [self.workers["cpu"].profile.id] if "cpu" in self.workers else []}}

    async def shutdown(self):
        await self.hold("shutdown", True)
        await self.unload_gpu()
        for mode in tuple(self.workers):
            await self.unload(mode)


def process_running(names):
    return any((proc.info.get("name") or "").casefold() in names
               for proc in psutil.process_iter(["name"], ad_value=""))
