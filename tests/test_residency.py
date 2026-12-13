import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from box.config import GPUMemory, Profile, Settings
from box.engine import Scheduler
from box import gaming
from box import engine


def test_cancelled_request_waits_for_worker_to_stop(monkeypatch):
    async def verify():
        started = asyncio.Event()
        finish = asyncio.Event()
        finished = asyncio.Event()

        async def close(_process, _descendants):
            started.set()
            await finish.wait()
            finished.set()

        monkeypatch.setattr(engine, "_stop_process", close)
        task = asyncio.create_task(engine.stop_process(object()))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(verify())


def test_stopping_an_exited_wrapper_still_releases_its_known_children(monkeypatch):
    child = object()
    stopped = []
    monkeypatch.setattr(engine, "stop_children", stopped.extend)
    asyncio.run(engine.stop_process(SimpleNamespace(returncode=1), (child,)))
    assert stopped == [child]


def test_steam_game_detection_uses_executable_path_and_pid(monkeypatch):
    monkeypatch.setattr(gaming, "os", SimpleNamespace(name="nt"))
    processes = [
        SimpleNamespace(info={"pid": 7, "exe": r"C:\Program Files\Steam\steam.exe", "create_time": 1}),
        SimpleNamespace(info={"pid": 9, "exe": r"D:\SteamLibrary\steamapps\common\Game\game.exe", "create_time": 2}),
    ]
    monkeypatch.setattr(gaming.psutil, "process_iter", lambda *_args, **_kwargs: processes)
    monkeypatch.setattr(gaming.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(stdout="7 90\n9 11\n"))
    assert gaming.steam_games() == {9: 2}
    assert gaming.busy_gpu_games(gaming.steam_games()) == {9: 2}


def test_gpu_coexistence_and_parallel_cpu_work(monkeypatch):
    async def verify():
        config = SimpleNamespace(settings=Settings(), priority=lambda profile: 10, enabled=lambda profile: True)
        client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200)))
        memory = {
            "at": time.time(),
            "gpus": [{"total_mib": 8192, "used_mib": 4800}],
            "ram": {"total_bytes": 16 << 30, "used_bytes": 10 << 30},
        }
        monitor = SimpleNamespace(resources=memory, sample=AsyncMock(return_value=memory))
        scheduler = Scheduler(config, client, monitor)
        launched = []

        async def launch(profile, mode, **kwargs):
            process = SimpleNamespace(returncode=None, pid=1)
            launched.append((profile.id, mode))
            return process

        async def stop(process, _descendants):
            process.returncode = 0

        monkeypatch.setattr(scheduler, "launch", launch)
        monkeypatch.setattr("box.engine.child_processes", lambda _: [])
        monkeypatch.setattr("box.engine.local_port", lambda: 8780)
        monkeypatch.setattr("box.engine.stop_process", stop)
        common = {"kind": "llm", "command": ["test-engine"], "context": 8192,
                  "gpu_memory": GPUMemory(vram_mib=1000, ram_mib=700, max_context=8192)}
        chat = Profile(id="chat", title="Chat", **{**common, "command": ["test-engine", "--ctx-size", "8192"]})
        embed = Profile(id="embed", title="Embed", modes=["cpu", "gpu"], **{**common, "kind": "embeddings"})
        speech = Profile(id="speech", title="Speech", **{**common, "kind": "tts"})
        async with scheduler.slot(chat, "gpu"):
            first = await scheduler.server(chat, "gpu")
            assert scheduler.mode(embed, "auto", 2) == "cpu"
            async with scheduler.slot(embed, "cpu"):
                cpu = await scheduler.server(embed, "cpu")
                assert scheduler.status()["active"] == {"gpu": "chat", "cpu": "embed"}
        assert scheduler.mode(embed, "auto", 12) == "gpu"
        async with scheduler.slot(speech, "gpu"):
            voice = await scheduler.server(speech, "gpu")
            assert set(scheduler.status()["resident"]["gpu"]) == {"chat", "speech"}
        async with scheduler.slot(chat, "gpu"):
            assert await scheduler.server(chat, "gpu") is first
        assert launched.count(("chat", "gpu")) == 1
        assert cpu.process.returncode is None and voice.process.returncode is None

        strata_command = [*chat.command, "--engine", "strata"]
        one = chat.model_copy(update={"id": "strata-one", "command": strata_command})
        two = chat.model_copy(update={"id": "strata-two", "command": strata_command})
        async with scheduler.slot(one, "gpu"):
            old_strata = await scheduler.server(one, "gpu")
        async with scheduler.slot(two, "gpu"):
            await scheduler.server(two, "gpu")
            assert {worker.profile.id for worker in scheduler.gpu_workers()} & {one.id, two.id} == {two.id}
            assert old_strata.process.returncode == 0

        memory["ram"]["used_bytes"] = 16 << 30
        assert not scheduler.headroom(memory, embed)
        async with scheduler.slot(embed, "gpu"):
            await scheduler.server(embed, "gpu")
        assert first.process.returncode == voice.process.returncode == 0
        assert scheduler.status()["resident"] == {"gpu": ["embed"], "cpu": ["embed"]}
        await scheduler.shutdown()
        assert scheduler.status()["resident"] == {"gpu": [], "cpu": []}

    asyncio.run(verify())
