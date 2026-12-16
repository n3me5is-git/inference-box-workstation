import asyncio
import os
import subprocess
from contextlib import contextmanager, suppress

import httpx
import uvicorn
from fastapi import HTTPException

from .api import API
from .cloud_routes import reported_urls
from .responses_api import History
from .progress import Requests
from .engine import Scheduler, stop_process
from .monitoring import Monitoring
from .media import MediaQueue
from .ffmpeg_jobs import FFmpegJobs
from .tunnel_credentials import TunnelCredentials, verify_token


class Tunnel:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.reader = None
        self.urls = []
        self.mode = None
        self.error = None
        self.credentials = TunnelCredentials(config.tunnel_credentials_path, machine=config.service_secrets)
        self.lock = asyncio.Lock()

    def status(self):
        active = self.process is not None and self.process.returncode is None
        urls = self.urls if active else []
        return {"running": active, "url": urls[0] if urls else None, "urls": urls,
                "mode": self.mode if active else None,
                "error": self.error, **self.credentials.status()}

    async def start(self, mode, token=None):
        async with self.lock:
            await self.launch(mode, token)

    async def launch(self, mode, token):
        if self.status()["running"]:
            raise HTTPException(409, "A tunnel is already running")
        if not self.config.credentials["keys"]:
            raise HTTPException(409, "Create an API key before starting a tunnel")
        if mode not in {"quick", "named"}:
            raise HTTPException(400, "Choose quick or named tunnel")
        origin = f"http://127.0.0.1:{self.config.startup.tunnel_port}"
        executable = self.config.settings.cloudflared
        bundled = self.config.root / "Engines/Cloudflared/cloudflared.exe"
        if executable == "cloudflared" and bundled.is_file():
            executable = str(bundled)
        command = [executable, "tunnel", "--no-autoupdate", "--loglevel", "info"]
        env = os.environ.copy()
        env.pop("TUNNEL_TOKEN", None)
        if mode == "quick":
            command += ["--url", origin]
        else:
            try:
                token = verify_token(token if token is not None else self.credentials.token())
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            env["TUNNEL_TOKEN"] = token
            command += ["run"]
        try:
            self.process = await asyncio.create_subprocess_exec(
                *command, env=env, stdin=subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, limit=2**20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        except OSError as exc:
            raise HTTPException(503, "cloudflared executable not found") from exc
        self.mode = mode
        self.urls = []
        self.error = None
        self.reader = asyncio.create_task(self.read_address(self.process))

    async def read_address(self, process):
        async for line in process.stdout:
            if self.process is process:
                urls = reported_urls(line.decode("utf-8", errors="replace"), self.mode, self.config.startup.tunnel_port)
                if urls is not None:
                    self.urls = urls
        await process.wait()
        if self.process is process and process.returncode:
            self.error = "Cloudflared si è chiuso. Verifica token e configurazione del tunnel."

    async def auto_start(self, servers, stop):
        if not self.credentials.status()["autostart"]:
            return
        while not all(server.started for server in servers):
            if stop.is_set():
                return
            await asyncio.sleep(.2)
        try:
            await self.start("named")
        except HTTPException as exc:
            self.error = str(exc.detail)

    async def stop(self):
        async with self.lock:
            await self.close()

    async def close(self):
        if self.process:
            process = self.process
            self.process = None
            await stop_process(process)
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.reader = None
        self.urls = []
        self.mode = None
        self.error = None


class AppServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield


class Runtime:
    def __init__(self, config, tray_token=None):
        self.config = config
        self.tray_token = tray_token
        self.stop = asyncio.Event()
        self.client = httpx.AsyncClient(trust_env=False)
        self.monitoring = Monitoring(config)
        self.scheduler = Scheduler(config, self.client, self.monitoring)
        self.media = MediaQueue(config, self.scheduler, self.client, self.monitoring)
        self.custom_contexts = {}
        self.transcode_lock = asyncio.Lock()
        self.ffmpeg_jobs = FFmpegJobs(self)
        self.responses = History()
        self.requests = Requests()
        self.tunnel = Tunnel(config)
        self.api = API(self)

    async def serve(self):
        from .admin import admin_app

        config = self.config
        settings = config.startup
        if settings.admin_host == "0.0.0.0" and not config.credentials.get("password"):
            raise ValueError("Change the initial administrator password before enabling LAN settings")
        listeners = (
            (self.api.app, settings.api_host, settings.api_port),
            (admin_app(self), settings.admin_host, settings.admin_port),
            (API(self, strict=True).app, "127.0.0.1", settings.tunnel_port),
        )
        servers = [
            AppServer(uvicorn.Config(app, host=host, port=port, access_log=False,
                                     log_level="warning", proxy_headers=False,
                                     lifespan="off", timeout_graceful_shutdown=6))
            for app, host, port in listeners
        ]
        stale_inputs = await asyncio.to_thread(self.media.abandoned_inputs)
        tasks = [asyncio.create_task(server.serve()) for server in servers]
        autostart = asyncio.create_task(self.tunnel.auto_start(servers, self.stop))
        maintenance = [asyncio.create_task(self.scheduler.watch()), asyncio.create_task(self.media.watch(stale_inputs)),
                       asyncio.create_task(self.responses.watch()), asyncio.create_task(self.requests.watch()),
                       asyncio.create_task(self.monitoring.watch()), asyncio.create_task(self.ffmpeg_jobs.watch())]
        stopping = asyncio.create_task(self.stop.wait())
        try:
            done, _ = await asyncio.wait([*tasks, *maintenance, stopping], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                await task
        finally:
            stopping.cancel()
            autostart.cancel()
            for task in maintenance:
                task.cancel()
            await asyncio.gather(autostart, *maintenance, return_exceptions=True)
            await self.tunnel.stop()
            await self.scheduler.hold("shutdown", True)
            await self.media.close()
            for server in servers:
                server.should_exit = True
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 8)
            await self.ffmpeg_jobs.close()
            await self.scheduler.shutdown()
            await self.client.aclose()
