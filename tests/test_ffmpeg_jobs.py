import asyncio
import base64
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from box import ffmpeg_jobs
from box.api import API
from box.media_mcp import PATH
from box.security import issue_key
from test_gateway import box


def test_uploaded_ffmpeg_jobs_and_single_use_assets(box, monkeypatch):
    box.config.settings.ffmpeg_binary = sys.executable
    service = box.ffmpeg_jobs
    root = box.media.input_directory

    async def render(executable, args):
        assert executable == Path(sys.executable)
        assert args[args.index("-i") + 1].startswith(str(root))
        assert Path(args[args.index("-i") + 1]).read_bytes() == b"input"
        assert ("h264_nvenc" in args) == ("mp4" in args)
        for arg in args:
            if "output-" in arg:
                Path(arg).write_bytes(b"output")

    monkeypatch.setattr(ffmpeg_jobs, "run_process", render)

    async def verify():
        lan = httpx.ASGITransport(app=box.api.app, client=("192.168.10.77", 34000))
        strict = httpx.ASGITransport(app=API(box, strict=True).app, client=("127.0.0.1", 34000))
        outsider = httpx.ASGITransport(app=box.api.app, client=("192.168.10.78", 34000))
        key = issue_key(box.config, "media", [], [ffmpeg_jobs.JOBS, PATH])
        auth = {"Authorization": "Bearer " + key["token"]}
        uploads, jobs = ffmpeg_jobs.UPLOADS, ffmpeg_jobs.JOBS

        async with (
            httpx.AsyncClient(transport=lan, base_url="http://192.168.10.12") as client,
            httpx.AsyncClient(transport=strict, base_url="https://test.trycloudflare.com", headers=auth) as remote,
            httpx.AsyncClient(transport=outsider, base_url="http://192.168.10.12") as stranger,
        ):
            assert (await client.get(uploads)).json()["max_input_bytes"] == 5_000_000_000
            assert (await remote.get(uploads)).json()["max_input_bytes"] == 300_000_000
            assert (await remote.post(uploads, json={"format": "mp4", "size": 300_000_001})).status_code == 413

            upload = (await client.post(uploads, json={"format": "mp4", "size": 5})).json()
            url = upload["upload_url"]
            assert (await stranger.get(url)).status_code == 404
            assert (await client.put(url, params={"offset": 1}, content=b"input")).status_code == 409
            assert (await client.put(url, params={"offset": 0}, content=b"input!")).status_code == 413
            assert (await client.put(url, params={"offset": 0}, content=b"in")).json()["offset"] == 2
            assert (await client.put(url, params={"offset": 2}, content=b"put")).json()["complete"]
            options = {"inputs": [upload["id"]],
                       "outputs": [{"filename": "result.mp4", "format": "mp4"},
                                   {"filename": "audio.wav", "format": "wav"}],
                       "args": ["-ss", "0.5", "-i", "@output", "-vn", "@output"]}
            unsafe = {**options, "args": ["-i", "-filter_complex", "movie=secret.mp4", "@output", "@output"]}
            assert (await client.post(jobs, json=unsafe)).status_code == 400
            response = await client.post(jobs, json=options)
            assert response.status_code == 202
            job_id = response.json()["id"]
            await box.media.jobs[job_id].task
            assert (await client.get(url)).status_code == 404
            assert len(list(root.iterdir())) == 1
            first, second = (await client.get(f"{jobs}/{job_id}")).json()["result"]["files"]
            assert (await stranger.get(first["url"])).status_code == 404
            assert (await client.get(first["url"], headers={"Range": "bytes=0-1"})).status_code == 416
            response = await client.get(first["url"])
            assert response.headers["content-type"] == "video/mp4"
            assert response.content == b"output"
            assert (await client.get(first["url"])).status_code == 404
            assert (await client.get(f"{jobs}/{job_id}")).json()["result"]["files"] == [second]
            assert (await client.delete(f"{jobs}/{job_id}")).json()["status"] == "cancelled"
            assert not list(root.iterdir())

            async def tool(name, args):
                response = await remote.post(PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": name, "arguments": args}})
                result = response.json()["result"]
                assert not result.get("isError"), result
                return result["structuredContent"]

            source = await tool("ffmpeg_upload", {"format": "wav", "size": 5,
                                                  "data_base64": base64.b64encode(b"input").decode()})
            assert source["complete"]
            job = await tool("ffmpeg_transcode", {"inputs": [source["id"]],
                                                 "outputs": [{"filename": "result.wav", "format": "wav"}]})
            await box.media.jobs[job["id"]].task
            result = await tool("job_result", {"job_id": job["id"]})
            [asset] = result["result"]["files"]
            assert (await remote.get(asset["url"])).content == b"output"
            assert (await remote.get(asset["url"])).status_code == 404
            await tool("job_cancel", {"job_id": job["id"]})
            assert not service.uploads and not list(root.iterdir())

    asyncio.run(verify())


def test_interrupted_ffmpeg_download_keeps_asset(tmp_path):
    async def verify():
        file = tmp_path / "asset"
        file.write_bytes(b"0123456789" * 20_000)
        asset = ffmpeg_jobs.Asset("1", "video.mp4", "mp4", file)
        job = SimpleNamespace(assets={"1": asset}, sending={"1"})

        async def receive():
            return {"type": "http.disconnect"}

        async def send(_message):
            pass

        async def app(scope, incoming, outgoing):
            scope["ibox_ffmpeg_asset"] = (job, asset)
            await outgoing({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"200000")]})
            await outgoing({"type": "http.response.body", "body": b"0123", "more_body": True})
            await incoming()

        await ffmpeg_jobs.DownloadLifecycle(app)(
            {"type": "http", "path": ffmpeg_jobs.JOBS + "/job/assets/1"}, receive, send)
        assert file.exists()
        assert job.assets["1"] is asset
        assert not job.sending

    asyncio.run(verify())
