import asyncio
import json
import os
import re
import secrets
import subprocess
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path

from fastapi import HTTPException, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .engine import stop_process
from .ffmpeg_contract import CACHE_PAGES, OUTPUT, PAGE, PATH, parse_job
from .security import principal_for


def limits_for_range(value, size):
    if value is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if not match or not any(match.groups()):
        raise ValueError("Invalid range")
    start, end = match.groups()
    if start:
        lo, hi = int(start), min(int(end), size - 1) if end else size - 1
    else:
        lo, hi = max(0, size - int(end)), size - 1
    if lo > hi:
        raise ValueError("Unsatisfiable range")
    return lo, hi


class RangeSource:
    def __init__(self, size, read, cache_pages=CACHE_PAGES):
        self.size = size
        self.read = read
        self.cache_pages = cache_pages
        self.path = "/" + secrets.token_urlsafe(24)
        self.pages = OrderedDict()
        self.lock = asyncio.Lock()
        self.connections = set()

    async def page(self, offset):
        async with self.lock:
            if offset in self.pages:
                self.pages.move_to_end(offset)
                return self.pages[offset]
            length = min(PAGE, self.size - offset)
            block = await self.read(offset, length)
            if len(self.pages) == self.cache_pages:
                self.pages.popitem(last=False)
            self.pages[offset] = block
            return block

    async def serve(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            request, *headers = raw.decode("ascii").split("\r\n")
            method, path, _ = request.split()
            if path != self.path or method not in {"GET", "HEAD"}:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            ranges = [header.split(":", 1)[1].strip() for header in headers if header.lower().startswith("range:")]
            try:
                if len(ranges) > 1:
                    raise ValueError("Multiple ranges")
                lo, hi = limits_for_range(ranges[0] if ranges else None, self.size)
            except ValueError:
                writer.write((f"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */{self.size}\r\n"
                              "Content-Length: 0\r\nConnection: close\r\n\r\n").encode())
                await writer.drain()
                return
            status = "206 Partial Content" if ranges else "200 OK"
            content_range = f"Content-Range: bytes {lo}-{hi}/{self.size}\r\n" if ranges else ""
            writer.write((f"HTTP/1.1 {status}\r\nContent-Length: {hi - lo + 1}\r\n{content_range}"
                          "Accept-Ranges: bytes\r\nConnection: close\r\n\r\n").encode())
            await writer.drain()
            while method == "GET" and lo <= hi:
                start = lo // PAGE * PAGE
                block = await self.page(start)
                end = min(start + len(block), hi + 1)
                writer.write(block[lo - start:end - start])
                await writer.drain()
                lo = end
        except (OSError, EOFError, ValueError, TimeoutError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            self.connections.discard(task)

    async def close(self):
        tasks = list(self.connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pages.clear()


class InputRelay:
    def __init__(self, send, legacy):
        self.send = send
        self.legacy = legacy
        self.lock = asyncio.Lock()
        self.pending = None

    async def read(self, index, offset, length):
        async with self.lock:
            future = asyncio.get_running_loop().create_future()
            self.pending = (future, offset, length)
            try:
                message = {"op": "read", "offset": offset, "length": length}
                if not self.legacy:
                    message["source"] = index
                await self.send(message)
                return await asyncio.wait_for(future, timeout=90)
            finally:
                self.pending = None

    def feed(self, block):
        if self.pending is None or block is None:
            raise ValueError("Unexpected FFmpeg input")
        future, offset, length = self.pending
        if future.done() or (offset is not None and len(block) != length) or len(block) > length:
            raise ValueError("Unexpected FFmpeg input size")
        future.set_result(block)


class OutputRelay:
    def __init__(self, pipe, channel):
        self.pipe = pipe
        self.channel = channel
        self.finished = asyncio.Event()
        self.connection = None
        self.server = None

    async def listen(self):
        self.server = await asyncio.start_server(self.accept, "127.0.0.1", 0)
        return f"tcp://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def accept(self, reader, writer):
        if self.connection is not None:
            writer.close()
            return
        self.connection = asyncio.current_task()
        try:
            self.server.close()
            await self.pipe(reader, self.channel)
        finally:
            writer.close()
            self.finished.set()

    async def close(self):
        if self.server is not None:
            self.server.close()
        if self.connection is not None:
            self.connection.cancel()
            await asyncio.gather(self.connection, return_exceptions=True)
        if self.server is not None:
            await self.server.wait_closed()


async def ffmpeg_session(socket, executable, scheduler, stopping):
    process = None
    tasks = set()
    inputs = []
    outputs = []
    send_lock = asyncio.Lock()

    async def control(message):
        async with send_lock:
            await socket.send_json(message)

    async def pipe(stream, channel):
        while chunk := await stream.read(64 * 1024):
            async with send_lock:
                await socket.send_bytes(channel + chunk)

    async def receive(relay):
        while True:
            event = await socket.receive()
            if event["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            relay.feed(event.get("bytes"))

    async def wait_for_pause():
        while not stopping.is_set() and not scheduler.holds:
            await asyncio.sleep(.5)
        raise ValueError("Transcoding stopped because the worker is paused or shutting down")

    await socket.accept()
    try:
        message = await asyncio.wait_for(socket.receive_text(), timeout=10)
        if len(message) > 32768:
            raise ValueError("FFmpeg request too large")
        job = parse_job(json.loads(message))
        relay = InputRelay(control, job.legacy)
        source_args = []
        pipe_index = None
        for index, (demuxer, size) in enumerate(job.sources):
            if size is None:
                pipe_index = index
                source_args.append(("-protocol_whitelist", "pipe", "-f", demuxer, "-i", "pipe:0"))
                continue

            async def read(offset, length, source_index=index):
                return await relay.read(source_index, offset, length)

            source = RangeSource(size, read, CACHE_PAGES // len(job.sources))
            listener = await asyncio.start_server(source.serve, "127.0.0.1", 0, limit=8192)
            inputs.append((source, listener))
            url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}{source.path}"
            source_args.append(("-protocol_whitelist", "http,tcp", "-f", demuxer, "-i", url))

        args = [job.probe] if job.probe else []
        progress_url = None
        source_items = iter(source_args)
        target_index = 0
        for group in job.groups:
            if group == ("-i",):
                args.extend(next(source_items))
            elif group == (OUTPUT,):
                target = job.targets[target_index]
                if target in {"mp4", "mov"}:
                    args.extend(["-movflags", "+frag_keyframe+empty_moov+default_base_moof"])
                if job.legacy or target == "null":
                    output_url = "pipe:1"
                else:
                    output = OutputRelay(pipe, b"O" + bytes([target_index]))
                    outputs.append(output)
                    output_url = await output.listen()
                args.extend(["-f", target, output_url])
                target_index += 1
            elif group == ("-progress", "pipe:1"):
                if progress_url is None:
                    progress = OutputRelay(pipe, b"P")
                    outputs.append(progress)
                    progress_url = await progress.listen()
                args.extend(["-progress", progress_url])
            else:
                args.extend(group)

        env = {key: value for key, value in os.environ.items()
               if key.casefold() not in {"http_proxy", "https_proxy", "all_proxy", "ffreport"}}
        process = await asyncio.create_subprocess_exec(
            str(executable), "-nostdin", *args,
            stdin=subprocess.PIPE if pipe_index is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        await control({"op": "started"})

        async def stdin():
            try:
                while block := await relay.read(pipe_index, None, PAGE):
                    process.stdin.write(block)
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        async def finish():
            await asyncio.gather(pipe(process.stdout, b"O" if job.legacy else b"P"), pipe(process.stderr, b"E"))
            code = await process.wait()
            await asyncio.wait_for(asyncio.gather(*(output.finished.wait() for output in outputs
                                                    if output.connection or (code == 0 and output.channel != b"P"))), 10)
            return code

        done = asyncio.create_task(finish())
        tasks = {done, asyncio.create_task(receive(relay)), asyncio.create_task(wait_for_pause())}
        if pipe_index is not None:
            tasks.add(asyncio.create_task(stdin()))
        async with asyncio.timeout(3600):
            while True:
                completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if done in completed:
                    await control({"op": "exit", "code": done.result()})
                    break
                for task in completed:
                    task.result()
                    tasks.remove(task)
    except (WebSocketDisconnect, ConnectionError):
        pass
    except (OSError, ValueError, TimeoutError) as exc:
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await control({"op": "error", "message": str(exc) if isinstance(exc, ValueError) else
                           "FFmpeg process or communication failed"})
    finally:
        for task in tasks:
            task.cancel()
        if process is not None:
            await stop_process(process)
        await asyncio.gather(*tasks, return_exceptions=True)
        for source, listener in inputs:
            listener.close()
            await source.close()
            await listener.wait_closed()
        for output in outputs:
            await output.close()
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await socket.close()


async def serve(socket, runtime, strict):
    config = runtime.config
    try:
        if not config.settings.ffmpeg_bridge:
            raise HTTPException(404, "FFmpeg bridge is disabled")
        if socket.headers.get("origin"):
            raise HTTPException(403, "Use a native FFmpeg client")
        principal_for(socket, config, strict).require(PATH)
        if runtime.transcode_lock.locked() or runtime.scheduler.holds:
            raise HTTPException(503, "FFmpeg worker is busy or paused")
        executable = resolve_executable(config)
    except HTTPException as exc:
        await socket.send_denial_response(JSONResponse({"error": exc.detail}, status_code=exc.status_code))
        return
    async with runtime.transcode_lock:
        await ffmpeg_session(socket, executable, runtime.scheduler, runtime.stop)


def resolve_executable(config):
    fallback = config.root / "Engines/FFmpeg/runtime/ffmpeg.exe"
    executable = Path(config.settings.ffmpeg_binary) if config.settings.ffmpeg_binary else fallback
    if not executable.is_absolute() or not executable.is_file():
        raise HTTPException(503, "FFmpeg executable is unavailable")
    return executable
