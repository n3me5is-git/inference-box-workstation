import asyncio
import os
from types import SimpleNamespace

import httpx
import pytest

from box import web_tools
from box.config import Settings
from box.service import Tunnel
from box.tunnel_credentials import TunnelCredentials


@pytest.mark.skipif(os.name != "nt", reason="Windows console creation flags")
def test_fetch_worker_and_cleanup_run_without_console(monkeypatch):
    seen = []

    def spawn(*args, **kwargs):
        seen.append((args, kwargs))
        return "process"

    from mcp_server_fetch import readability_js
    monkeypatch.setattr(web_tools.subprocess, "Popen", spawn)
    monkeypatch.setattr(web_tools.subprocess, "run", spawn)
    module = readability_js.subprocess
    assert module.Popen(["fetch-worker"], stdout=module.PIPE) == "process"
    assert module.run(["taskkill"], creationflags=module.CREATE_NEW_PROCESS_GROUP) == "process"
    assert seen == [
        ((["fetch-worker"],), {"stdout": module.PIPE, "creationflags": module.CREATE_NO_WINDOW}),
        ((["taskkill"],), {"creationflags": module.CREATE_NO_WINDOW | module.CREATE_NEW_PROCESS_GROUP}),
    ]


def test_search_retries_and_uses_only_keyless_providers(monkeypatch):
    calls = []

    async def ddg(_query, _count):
        calls.append("duckduckgo")
        return []

    async def instant(_query, _count):
        calls.append("instant")
        return []

    async def fallback(_query, _count, backend):
        calls.append(backend)
        if backend == "mojeek" and calls.count("mojeek") == 2:
            return [{"title": "Example", "url": "https://example.com", "provider": backend}]
        return []

    monkeypatch.setattr(web_tools, "duckduckgo_web", ddg)
    monkeypatch.setattr(web_tools, "ddgs_web", fallback)
    monkeypatch.setattr(web_tools, "instant_answers", instant)
    assert asyncio.run(web_tools.search("test", 1, "auto", 2))[0]["provider"] == "mojeek"
    assert calls.count("duckduckgo") == 2 and set(calls) == {
        "duckduckgo", "instant", "yahoo", "mojeek", "wikipedia",
    }


def test_search_respects_retry_after_across_duckduckgo_transports(monkeypatch):
    from fastapi import HTTPException

    calls = []

    def too_many(request):
        calls.append(request.method)
        return httpx.Response(429, headers={"Retry-After": "75"})

    client = httpx.AsyncClient
    monkeypatch.setattr(web_tools, "provider_retry_at", {})
    monkeypatch.setattr(web_tools.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(too_many), **kwargs))

    async def verify():
        for _ in range(2):
            with pytest.raises(HTTPException) as result:
                await web_tools.search("example", backend="duckduckgo", attempts=3)
            assert result.value.status_code == 429
            assert int(result.value.headers["Retry-After"]) >= 74
        assert calls == ["GET"]

    asyncio.run(verify())


def test_fallback_search_reads_retry_after_from_provider(monkeypatch):
    from fastapi import HTTPException

    calls = []

    def too_many(request):
        calls.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "90"})

    client = httpx.Client
    monkeypatch.setattr(web_tools, "provider_retry_at", {})
    monkeypatch.setattr(web_tools.httpx, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(too_many), **kwargs))

    with pytest.raises(HTTPException) as result:
        asyncio.run(web_tools.search("example", backend="mojeek", attempts=3))
    assert result.value.status_code == 429
    assert int(result.value.headers["Retry-After"]) >= 89 and len(calls) == 1


def test_duckduckgo_html_get_uses_upstream_parser(monkeypatch):
    def page(request):
        assert request.method == "GET" and request.url.params["q"] == "Python pathlib"
        assert "b" not in request.url.params and "kl" not in request.url.params
        assert request.url.params["kp"] == "-1"
        return httpx.Response(200, text="""
            <div class='result'><h2 class='result__title'>
            <a href='https://docs.python.org/3/library/pathlib.html'>pathlib</a></h2>
            <div class='result__snippet'>Object-oriented paths</div></div>
        """)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(web_tools.httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(page), **kwargs,
    ))
    rows = asyncio.run(web_tools.duckduckgo_web("Python pathlib", 3))
    assert rows == [{"title": "pathlib", "url": "https://docs.python.org/3/library/pathlib.html",
                     "snippet": "Object-oriented paths", "provider": "duckduckgo"}]


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is a Windows facility")
def test_tunnel_token_is_saved_for_current_account_and_autostarts(tmp_path, monkeypatch):
    stored = TunnelCredentials(tmp_path / "tunnel.json")
    token = "example-unusable-cloudflare-token"
    stored.save(token, True)
    assert token not in stored.path.read_text()
    assert stored.token() == token and stored.status() == {"saved_token": True, "autostart": True}
    settings = Settings()
    config = SimpleNamespace(state=tmp_path, root=tmp_path, settings=settings, startup=settings,
                             credentials={"keys": [{"id": "example-bearer"}]},
                             tunnel_credentials_path=stored.path, service_secrets=False)
    tunnel = Tunnel(config)
    seen = []

    async def launch(*args, **kwargs):
        seen.append((args, kwargs["env"]["TUNNEL_TOKEN"]))
        async def wait():
            return 0
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.STDOUT

        async def stdout():
            yield b'INF Updated to new configuration config={"ingress":[{"hostname":"api.example.net","service":"http://127.0.0.1:8782"}]}'
        return SimpleNamespace(returncode=None, stdout=stdout(), wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    async def startup():
        await tunnel.auto_start([SimpleNamespace(started=True)], asyncio.Event())
        await tunnel.reader
        assert tunnel.status()["urls"] == ["https://api.example.net"]

    asyncio.run(startup())
    assert len(seen) == 1 and seen[0][1] == token and token not in seen[0][0]
    stored.save(None, False, forget=True)
    assert not stored.status()["autostart"] and stored.token() is None
