import asyncio

import httpx

from box.media_mcp import PATH
from test_gateway import box


def test_music_survives_mcp_wait_deadline_while_chat_owns_gpu(box, monkeypatch):
    async def verify():
        chat = box.config.profiles["test-text"]
        music = box.config.profiles["test-image"].model_copy(
            update={"id": "test-music", "kind": "music", "adapter": "music"})
        box.config.profiles[music.id] = music

        class Worker:
            url = "http://127.0.0.1:12345"

        async def server(profile, mode):
            assert profile.id == music.id and mode == "gpu"
            return Worker()

        async def generate(*args):
            return b"RIFF-test-audio"

        monkeypatch.setattr(box.scheduler, "server", server)
        monkeypatch.setattr(box.media, "music", generate)
        transport = httpx.ASGITransport(app=box.api.app, client=("192.168.10.77", 34000))
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        async with httpx.AsyncClient(transport=transport, base_url="http://192.168.10.12", headers=headers) as client:
            async def tool(name, arguments, **options):
                reply = await client.post(PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": name, "arguments": arguments}}, **options)
                assert reply.status_code == 200 and reply.headers["content-type"] == "application/json"
                output = reply.json()["result"]
                assert not output.get("isError"), output
                return output["structuredContent"]

            async with box.scheduler.slot(chat, "gpu"):
                queued = await asyncio.wait_for(tool("music", {"model": music.id,
                                                "parameters": {"caption": "Instrumental", "duration": 5}}), 1)
                arguments = {"job_id": queued["id"]}
                assert queued["status"] == "queued"
                assert queued["next_tool"] == {"name": "job_wait", "arguments": arguments}
                assert (await tool("job_wait", {**arguments, "timeout_seconds": 0.02}))["status"] == "queued"
                wait = asyncio.create_task(tool("job_wait", {**arguments, "timeout_seconds": 25}))
                await asyncio.sleep(0.02)
                wait.cancel()
                await asyncio.gather(wait, return_exceptions=True)
                still_queued = await tool("job_status", arguments)
                assert still_queued["progress"]["queue_position"] == 1
                assert not box.media.jobs[queued["id"]].task.done()

            completed = await tool("job_wait", arguments)
            assert completed["status"] == "completed"
            artifact = await tool("job_result", arguments)
            data = await client.get(artifact["result"]["url"])
            assert data.headers["content-type"] == "audio/wav" and data.content == b"RIFF-test-audio"

    asyncio.run(verify())
