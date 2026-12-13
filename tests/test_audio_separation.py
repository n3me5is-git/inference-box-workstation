import asyncio
import base64
import io
from pathlib import Path
import zipfile

import httpx

from box.audio_separation import PATH
from box.config import Profile
from box.media_mcp import PATH as MCP
from test_gateway import box


def test_audio_upload_and_mcp_share_scheduler_and_artifact_ownership(box, monkeypatch):
    profile = Profile(id="test-separator", title="Test separator", kind="audio-separation",
                      adapter="audio-cli", audio_operation="split-music", command=["placeholder"])
    box.config.profiles[profile.id] = profile
    wav = b"RIFF\x04\x00\x00\x00WAVE"
    sources = []

    async def render(model, device, destination, **values):
        assert model == profile and device == "gpu"
        source = Path(values["source_audio"])
        assert source.read_bytes() == wav
        sources.append(source)
        if values["audio_result_format"] == "files":
            destination.write_bytes(wav)
            destination.with_suffix(".instrumental.wav").write_bytes(wav)
        elif values["audio_stems"] == "instrumental":
            destination.write_bytes(wav)
        else:
            with zipfile.ZipFile(destination, "w") as archive:
                for stem in values["audio_stems"].split(","):
                    archive.writestr(stem + ".wav", wav)

    monkeypatch.setattr(box.scheduler, "run_file", render)

    async def verify():
        transport = httpx.ASGITransport(app=box.api.app, client=("192.168.10.77", 34000))
        async with httpx.AsyncClient(transport=transport, base_url="http://192.168.10.12") as client:
            catalog = (await client.get("/v1/catalog?type=audio-separation")).json()["data"]
            assert catalog[0]["audio_separation"]["stems"] == ["vocals", "instrumental"]
            assert profile.id not in {row["id"] for row in (await client.get("/v1/models")).json()["data"]}
            upload = await client.post(PATH, data={"model": profile.id},
                                       files={"file": ("untrusted.wav", wav, "audio/wav")})
            assert upload.status_code == 202
            job = box.media.jobs[upload.json()["id"]]
            await job.task
            assert job.status == "completed" and not sources[0].exists()
            result = await client.get(job.public()["result"]["url"])
            assert result.headers["content-type"] == "application/zip"
            with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
                assert archive.namelist() == ["vocals.wav", "instrumental.wav"]

            async def tool(name, arguments):
                reply = await client.post(MCP, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }, headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"})
                result = reply.json()["result"]
                assert not result.get("isError"), result
                return result["structuredContent"]

            submitted = await tool("separate_audio", {"model": profile.id,
                                                     "parameters": {"stem": "instrumental"},
                                                     "attachments": {"audio": base64.b64encode(wav).decode()}})
            await box.media.jobs[submitted["id"]].task
            audio = await tool("job_result", {"job_id": submitted["id"]})
            assert audio["result"]["mime_type"] == "audio/wav"
            assert audio["result"]["stems"] == ["instrumental"]
            assert not sources[1].exists()
            other_transport = httpx.ASGITransport(app=box.api.app, client=("192.168.10.78", 34000))
            async with httpx.AsyncClient(transport=other_transport, base_url="http://192.168.10.12") as other:
                assert (await other.get(audio["result"]["url"])).status_code == 404

            submitted = await tool("separate_audio", {"model": profile.id, "parameters": {"result_format": "files"},
                                                     "attachments": {"audio": base64.b64encode(wav).decode()}})
            await box.media.jobs[submitted["id"]].task
            audio = await tool("job_result", {"job_id": submitted["id"], "stem": "instrumental", "inline": True})
            [file] = audio["result"]["files"]
            assert file["stem"] == "instrumental"
            assert (await client.get(file["url"])).content == wav
            deleted = await client.delete(f"/v1/jobs/{submitted['id']}")
            assert deleted.json()["status"] == "cancelled"
            assert (await client.get(file["url"])).status_code == 404
            assert not list(box.media.directory.glob(f"{submitted['id']}.*"))

    asyncio.run(verify())
