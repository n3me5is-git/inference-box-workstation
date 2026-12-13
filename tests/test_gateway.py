import asyncio
import json
import sys

import httpx
import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from box.admin import admin_app
from box.api import API, CHAT, CONTEXT, EMBEDDINGS, IMAGES, IMAGE_QUEUE, MCP, MCP_FETCH, SYSTEM_ONE, TRANSCRIBE
from box.config import Configuration, Profile
from box.security import issue_key
from box.service import Runtime


@pytest.fixture
def box(tmp_path):
    profile_file = tmp_path / "profiles.json"
    model = {
        "id": "test-text", "title": "Test Chat", "kind": "llm",
        "modes": ["cpu", "gpu"], "command": [sys.executable, "--ctx-size", "24576"], "assets": [sys.executable],
        "context": 24576, "max_context": 65536, "context_presets": [16384, 65536],
        "reasoning": True, "tool_use": True,
    }
    image = {
        "id": "test-image", "kind": "image", "title": "Test image",
        "modes": ["gpu"], "adapter": "image-cli", "assets": [sys.executable],
        "command": [sys.executable, "-c",
                    "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'PNG')",
                    "{output}"],
    }
    embed = {**model, "id": "test-embed", "kind": "embeddings", "title": "Test embedding", "context_presets": []}
    profile_file.write_text(json.dumps([model, image, embed]), encoding="utf-8")
    return Runtime(Configuration(tmp_path, tmp_path, profile_file))


def test_tunnel_listener_never_uses_lan_bypass(box):
    strict = TestClient(API(box, strict=True).app, client=("127.0.0.1", 34000))
    direct = TestClient(box.api.app, client=("192.168.10.77", 34000), base_url="http://192.168.10.77")
    assert strict.get("/v1/models", headers={"CF-Connecting-IP": "192.168.1.1"}).status_code == 401
    assert direct.get("/v1/models").status_code == 200
    key = issue_key(box.config, "text only", ["test-text"], [CHAT])
    auth = {"Authorization": "Bearer " + key["token"]}
    assert {row["kind"] for row in strict.get("/v1/models", headers=auth).json()["data"]} == {"llm"}
    assert strict.post(EMBEDDINGS, headers=auth, json={"model": "test-embed", "input": "test"}).status_code == 403
    assert strict.post(MCP, headers=auth, json={"method": "tools/list"}).status_code == 403
    assert key["token"] not in box.config.credentials_path.read_text()


def test_quick_tunnel_accepts_buffered_chat_and_tool_calls(box, monkeypatch):
    box.tunnel.mode = "quick"
    box.config.settings.chat_web_search = "off"
    api = API(box, strict=True)
    client = TestClient(api.app, base_url="https://test.trycloudflare.com", client=("127.0.0.1", 34000))
    key = issue_key(box.config, "quick tunnel", ["test-text"], [CHAT])
    auth = {"Authorization": "Bearer " + key["token"]}
    call = {"id": "call_lookup", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    seen = []

    async def relay(_profile, _mode, route, *, data, stream, **_kwargs):
        assert route == CHAT and stream is False
        assert data["tools"] == tools
        seen.append(data.get("stream"))
        message = {"role": "assistant", "tool_calls": [call]}
        return JSONResponse({"choices": [{"message": message, "finish_reason": "tool_calls"}]})

    monkeypatch.setattr(api, "relay", relay)
    payload = {"model": "test-text", "messages": [{"role": "user", "content": "Look it up"}], "tools": tools}
    catalog = client.get("/v1/models/test-text", headers=auth).json()
    assert catalog["streaming"] is False
    for data in (payload, {**payload, "stream": False}):
        response = client.post(CHAT, headers=auth, json=data)
        assert response.status_code == 200 and response.headers["content-type"] == "application/json"
        assert response.json()["choices"][0]["message"]["tool_calls"] == [call]

    assert client.post(CHAT, headers=auth, json={**payload, "stream": True}).status_code == 400
    assert seen == [None, False]


def test_strata_live_progress_for_buffered_chat(box, monkeypatch):
    from types import SimpleNamespace

    from box.engine import Worker

    async def verify():
        profile = box.config.profiles["test-text"]
        monkeypatch.setattr(profile, "command", [sys.executable, "--engine", "strata"])
        box.config.settings.chat_web_search = "off"
        worker = Worker(profile, SimpleNamespace(returncode=None), 12345)
        box.scheduler.workers["gpu"] = worker
        entered, finish = asyncio.Event(), asyncio.Event()
        live = {"state": "reading", "prompt_read": 2400, "prompt_total": 3000,
                "reused": 400, "prefill_tok_s_mean": 495.8, "tail": "PRIVATE EXCERPT"}

        async def upstream(request):
            if request.url.path == "/metrics":
                return httpx.Response(200, json={"live": live})
            assert request.url.path == CHAT
            entered.set()
            await finish.wait()
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "Done"}}],
                "timings": {"prompt_n": 2600, "predicted_n": 256, "predicted_per_second": 42.4},
            })

        async def server(_profile, _mode):
            return worker

        identifier = "b" * 32
        headers = {"X-Inference-Request-ID": identifier}
        path = "/v1/requests/" + identifier
        direct = httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000))
        admin = httpx.ASGITransport(app=admin_app(box), client=("127.0.0.1", 34000))
        monkeypatch.setattr(box.scheduler, "server", server)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as engine,
            httpx.AsyncClient(transport=direct, base_url="http://127.0.0.1") as client,
            httpx.AsyncClient(transport=admin, base_url="http://127.0.0.1", auth=("admin", "admin")) as console,
        ):
            monkeypatch.setattr(box.api, "client", engine)
            monkeypatch.setattr(box.scheduler, "client", engine)
            reader = asyncio.create_task(box.scheduler.read_strata_progress(worker))
            task = asyncio.create_task(client.post(CHAT, headers=headers, json={
                "model": "test-text-gpu", "stream": False, "messages": [{"role": "user", "content": "Test"}],
            }))

            async def phase(name):
                async with asyncio.timeout(3):
                    while (state := (await client.get(path)).json()).get("phase") != name:
                        await asyncio.sleep(.025)
                    return state

            try:
                await asyncio.wait_for(entered.wait(), 2)
                state = await phase("prefill")
                assert (state["prompt_tokens"], state["percent"], state["tokens_per_second"]) == (2400, 80, 495.8)
                live.update(state="generating", generated=124, tok_s=42.2, tok_s_mean=41.8)
                state = await phase("generation")
                assert (state["generated_tokens"], state["tokens_per_second"]) == (124, 42.2)
                dashboard = (await console.get("/manage/live")).json()
                assert dashboard["gpu"]["tokens_per_second"] == 42.2
                assert "PRIVATE EXCERPT" not in json.dumps(dashboard)
                assert (await console.get("/manage/live", auth=None)).status_code == 401
                finish.set()
                assert (await asyncio.wait_for(task, 2)).status_code == 200
                assert (await phase("completed"))["timings"]["predicted_per_second"] == 42.4
                assert (await console.get("/manage/live")).json() == {}
            finally:
                reader.cancel()
                task.cancel()
                await asyncio.gather(reader, task, return_exceptions=True)

    asyncio.run(verify())


def test_system_one_aliases_share_permissions_and_preserve_structured_state(box, monkeypatch):
    profile = Profile(id="decision-test", title="Decision", kind="decision", command=[sys.executable])
    box.config.profiles[profile.id] = profile
    app = API(box, strict=True)
    calls = []

    async def relay(selected, mode, route, **kwargs):
        assert selected == profile and mode == "gpu" and route == SYSTEM_ONE
        calls.append(kwargs["data"])
        return {"answers": {"check": {"type": "noul", "noul": .9}}, "usage": {"output_tokens": 0}}

    monkeypatch.setattr(app, "relay", relay)
    client = TestClient(app.app)
    data = {"model": profile.id, "state": {"value": 7}, "questions": {"check": {"type": "noul", "instructions": "Is it odd?"}}}
    key = issue_key(box.config, "decisions", [profile.id], [SYSTEM_ONE])
    auth = {"Authorization": "Bearer " + key["token"]}
    assert client.post("/api/alpha/decisions", json=data).status_code == 401
    for path in (SYSTEM_ONE, "/v1/decisions", "/api/alpha/decisions"):
        assert client.post(path, headers=auth, json=data).json()["answers"]["check"]["noul"] == .9
    assert calls == [data] * 3
    assert client.post(SYSTEM_ONE, headers=auth, json={**data, "assets": ["http://localhost/private"]}).status_code == 400
    item = client.get("/v1/decisions/models", headers=auth).json()["data"][0]
    assert item["architecture"]["output_modalities"] == ["decisions"]
    assert item["endpoints"] == [SYSTEM_ONE]


def test_strata_context_variant_formats_the_engine_config(box):
    profile = Profile(id="strata-test", title="Strata", kind="llm",
                      command=[sys.executable, "--engine", "strata", "{engine_config}"],
                      engine_config={"args": ["--max-context", "32768", "--kv", "q4_0"]},
                      context=32768, max_context=98304, context_presets=[16384, 98304])
    long = Configuration.with_context(profile, 98304)
    assert long.command == profile.command
    assert profile.engine_config["args"][1] == "32768"
    assert long.engine_config["args"] == ["--max-context", "98304", "--kv", "q4_0"]
    box.config.profiles[profile.id] = profile
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    row = next(item for item in client.get("/v1/catalog").json()["data"] if item["id"] == profile.id)
    assert CHAT in row["endpoints"] and "/v1/completions" not in row["endpoints"]
    assert client.post("/v1/completions", json={"model": profile.id, "prompt": "ciao"}).status_code == 400


@pytest.mark.parametrize("authorization", ["Bearer", "Bearer local"])
def test_local_bearer_only_uses_the_existing_lan_exception(box, authorization):
    models = "/v1/models"
    local_bearer = {"Authorization": authorization}
    lan = TestClient(box.api.app, client=("192.168.10.77", 34000), base_url="http://192.168.10.1")
    remote = TestClient(box.api.app, client=("100.82.25.88", 34000), base_url="http://192.168.10.1")
    strict = TestClient(API(box, strict=True).app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    result = lan.get(models, headers=local_bearer)
    assert result.status_code == 200
    assert {row["kind"] for row in result.json()["data"]} == {"llm", "image", "embeddings"}
    assert lan.get(models, headers={"Authorization": "bEaReR  "}).status_code == 200
    assert lan.get(models, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert lan.get(models, headers={"Authorization": "Bearer Local"}).status_code == 401
    assert lan.get(models, headers={**local_bearer, "Host": "public.example.net"}).status_code == 401
    assert strict.get(models, headers=local_bearer).status_code == 401
    assert remote.get(models, headers={**local_bearer, "X-Forwarded-For": "192.168.10.77"}).status_code == 401

    box.config.settings.lan_empty_bearer = False
    assert lan.get(models, headers=local_bearer).status_code == 401
    assert lan.get(models).status_code == 200
    box.config.settings.lan_empty_bearer = True
    box.config.settings.lan_bypass = False
    assert lan.get(models, headers=local_bearer).status_code == 401
    assert lan.get(models).status_code == 401

    box.config.settings.auth_required = False
    assert strict.get(models).status_code == 401
    assert strict.get(models, headers=local_bearer).status_code == 401
    assert remote.get(models, headers=local_bearer).status_code == 401
    assert remote.get(models).status_code == 200
    assert lan.get(models, headers=local_bearer).status_code == 401
    assert lan.get(models).status_code == 200


def test_chatbox_import_follows_model_capabilities_and_key_permissions(box, monkeypatch):
    profile = box.config.profiles["test-text"]
    monkeypatch.setattr(profile, "command", [*profile.command, "--mmproj", "mmproj.gguf"])
    url = "http://192.168.10.1:8780"
    client = TestClient(box.api.app, client=("192.168.10.77", 34000), base_url=url)
    names = {row["id"]: row for row in client.get("/v1/models").json()["data"]}
    assert names == {row["id"]: row for row in client.get("/models").json()["data"]}
    assert {row["type"] for row in names.values()} == {"chat", "image", "embedding"}
    variant = names["test-text-16k"]
    assert variant["architecture"]["input_modalities"] == ["text", "image"]
    assert variant["streaming"]
    assert variant["supported_parameters"] == [
        "stream", "reasoning_effort", "reasoning_format", "tools", "tool_choice", "parallel_tool_calls",
    ]
    embed = client.get("/v1/catalog?type=embeddings").json()["data"][0]
    assert embed["architecture"]["output_modalities"] == ["embedding"] and embed["capabilities"] == []

    key = issue_key(box.config, "Chatbox", ["test-text-16k", "test-image"], [CHAT, IMAGE_QUEUE],
                    model_scope="exact")
    headers = {"Authorization": "Bearer " + key["token"]}
    config = client.get("/v1/chatbox/config", headers=headers)
    assert config.headers["cache-control"] == "no-store"
    assert config.json()["settings"] == {
        "apiHost": url + "/v1", "apiPath": "/chat/completions",
        "models": [{"modelId": "test-text-16k", "nickname": variant["name"], "type": "chat",
                    "capabilities": ["vision", "reasoning", "tool_use"], "contextWindow": 16384,
                    "reasoningEfforts": variant["reasoning_efforts"]}],
    }
    assert key["token"] not in config.text
    strict = TestClient(API(box, strict=True).app)
    assert strict.get("/v1/chatbox/config").status_code == 401
    assert strict.get("/v1/chatbox/config", headers=headers).status_code == 200
    combined = issue_key(box.config, "Typed", ["test-text-16k", "test-image", "test-embed-cpu"],
                         [CHAT, IMAGES, EMBEDDINGS], model_scope="exact")
    types = {row["modelId"]: row["type"] for row in client.get(
        "/v1/chatbox/config", headers={"Authorization": "Bearer " + combined["token"]},
    ).json()["settings"]["models"]}
    assert types == {"test-text-16k": "chat", "test-image": "image", "test-embed-cpu": "embedding"}

    box.config.settings.catalog_llm_embeddings_only = True
    box.config.settings.catalog_capabilities = False
    limited = client.get("/v1/models").json()["data"]
    assert {row["kind"] for row in limited} == {"llm", "embeddings"}
    assert all(not {"capabilities", "architecture", "supported_parameters"} & row.keys() for row in limited)
    assert "capabilities" not in client.get("/v1/models/test-text-16k").json()
    assert client.get("/v1/models?type=image").json()["data"][0]["id"] == "test-image"
    assert "capabilities" in client.get("/v1/catalog?type=llm").json()["data"][0]
    assert client.get("/v1/chatbox/config").json()["settings"]["models"][0]["capabilities"]

    box.config.settings.catalog_capabilities = True
    monkeypatch.setattr(profile, "tool_use", False)
    assert client.get("/v1/models/test-text-16k").json()["capabilities"] == ["vision", "reasoning"]


def test_rotate_key_preserves_permissions_and_invalidates_previous_token(box):
    admin = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1",
                       headers={"X-Inference-Box": "settings"})
    admin.auth = ("admin", "admin")
    api = TestClient(API(box, strict=True).app, client=("127.0.0.1", 34000))
    permissions = {"label": "Chatbox", "models": ["test-text-16k"], "endpoints": [CHAT], "model_scope": "exact"}
    key = admin.post("/manage/keys", json=permissions).json()
    path = f"/manage/keys/{key['id']}"
    assert not key["recoverable"]
    assert admin.post(path + "/reveal").status_code == 403
    assert admin.post(path + "/rotate", json={"recoverable": "false"}).status_code == 400
    old_headers = {"Authorization": "Bearer " + key["token"]}
    assert api.get("/v1/models", headers=old_headers).status_code == 200
    response = admin.post(path + "/rotate", json={})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    rotated = response.json()
    assert {name: value for name, value in rotated.items() if name != "token"} == {
        **permissions, "id": key["id"], "recoverable": False,
    }
    assert api.get("/v1/models", headers=old_headers).status_code == 401
    current = api.get("/v1/models", headers={"Authorization": "Bearer " + rotated["token"]})
    assert [row["id"] for row in current.json()["data"]] == ["test-text-16k"]
    assert rotated["token"] not in box.config.credentials_path.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_key_recovery_round_trips_dpapi_from_authenticated_lan(box, monkeypatch):
    headers = {"X-Inference-Box": "settings"}
    admin = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1", headers=headers)
    admin.auth = ("admin", "admin")
    permissions = {"label": "Chatbox", "models": ["test-text"], "endpoints": [CHAT]}
    assert admin.post("/manage/keys", json={**permissions, "recoverable": True}).status_code == 403
    box.config.change_password("a new local password")
    admin.auth = ("admin", "a new local password")
    app = admin_app(box)
    base_url = "http://192.168.10.1"
    lan = TestClient(app, client=("192.168.10.77", 34000), base_url=base_url, headers=headers)
    lan.auth = admin.auth
    assert lan.post("/manage/keys", json={**permissions, "recoverable": True}).status_code == 403
    box.config.save_settings({**box.config.settings.model_dump(), "admin_host": "0.0.0.0"})
    box.config.startup = box.config.settings.model_copy()
    assert lan.get("/manage/data").json()["key_recovery_available"]
    assert admin.get("/manage/data").json()["key_recovery_available"]
    result = lan.post("/manage/keys", json={**permissions, "recoverable": True})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    created = result.json()
    assert created["recoverable"]
    created_path = f"/manage/keys/{created['id']}"
    assert admin.post(created_path + "/reveal").json() == {"token": created["token"]}
    assert admin.delete(created_path).status_code == 200
    assert admin.post(created_path + "/reveal").status_code == 404
    legacy = admin.post("/manage/keys", json=permissions).json()
    assert admin.post(f"/manage/keys/{legacy['id']}/reveal").status_code == 409
    assert admin.put(f"/manage/keys/{legacy['id']}", json={**permissions, "recoverable": True}).status_code == 409
    path = f"/manage/keys/{legacy['id']}"
    key = lan.post(path + "/rotate", json={"recoverable": True}).json()
    assert key["id"] == legacy["id"] and key["recoverable"]
    saved = box.config.credentials_path.read_text(encoding="utf-8")
    assert key["token"] not in saved and "protected_token" in saved
    catalog = lan.get("/manage/data").text
    assert "protected_token" not in catalog and key["token"] not in catalog
    assert lan.post(path + "/reveal", headers={"X-Inference-Box": "invalid"}).status_code == 403
    assert lan.post(path + "/reveal", auth=("admin", "invalid")).status_code == 401
    assert lan.post(path + "/reveal", auth=None).status_code == 401
    untrusted = TestClient(app, client=("100.82.25.88", 34000), base_url=base_url, headers=headers)
    assert untrusted.post(path + "/reveal", auth=lan.auth).status_code == 403
    assert TestClient(box.api.app).post(path + "/reveal").status_code == 404

    restarted = Runtime(Configuration(box.config.base, box.config.root, box.config.profile_path))
    client = TestClient(admin_app(restarted), client=("192.168.10.77", 34000), base_url=base_url, headers=headers)
    client.auth = lan.auth
    revealed = client.post(path + "/reveal")
    assert revealed.json() == {"token": key["token"]} and revealed.headers["cache-control"] == "no-store"
    with monkeypatch.context() as patch:
        def fail_encryption(*_):
            raise ValueError("Cannot encrypt")
        patch.setattr("box.dpapi.protect", fail_encryption)
        assert client.post(path + "/rotate", json={}).status_code == 409
    assert restarted.config.credentials_path.read_text(encoding="utf-8") == saved
    rotated = client.post(path + "/rotate", json={}).json()
    assert rotated["token"] != key["token"] and rotated["recoverable"]
    assert client.post(path + "/reveal").json() == {"token": rotated["token"]}
    assert client.put(path, json={**permissions, "recoverable": False}).json()["recoverable"] is False
    assert client.post(path + "/reveal").status_code == 409
    assert "protected_token" not in restarted.config.credentials_path.read_text(encoding="utf-8")


def test_default_settings_secret_is_local_only(box):
    local = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    remote = TestClient(admin_app(box), client=("192.168.10.77", 34000), base_url="http://192.168.10.77")
    local.auth = remote.auth = ("admin", "admin")
    assert local.get("/").status_code == 200
    assert remote.get("/").status_code == 403
    settings = local.get("/manage/data").json()["settings"]
    settings["admin_host"] = "0.0.0.0"
    headers = {"X-Inference-Box": "settings"}
    assert local.put("/manage/settings", json=settings).status_code == 403
    assert local.put("/manage/settings", json=settings, headers=headers).status_code == 400
    assert local.put("/manage/password", json={"password": "a new local password"},
                     headers=headers).status_code == 200
    local.auth = ("admin", "a new local password")
    assert local.put("/manage/settings", json=settings, headers=headers).json()["restart_required"]
    remote.auth = local.auth
    assert remote.get("/").status_code == 403
    box.config.startup = box.config.settings.model_copy()
    assert remote.get("/").status_code == 200
    assert remote.get("/", auth=("admin", "wrong password")).status_code == 401
    outside = TestClient(admin_app(box), client=("100.82.25.88", 34000), base_url="http://192.168.10.77")
    assert outside.get("/", auth=local.auth, headers={"X-Forwarded-For": "192.168.10.77"}).status_code == 403


def test_async_artifact_owner_cancel_and_remove(box):
    async def verify():
        good = issue_key(box.config, "media", ["test-image"], [IMAGE_QUEUE])
        other = issue_key(box.config, "other", ["test-image"], [IMAGE_QUEUE])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app),
                                     base_url="http://local") as client:
            owner = {"Authorization": "Bearer " + good["token"]}
            stranger = {"Authorization": "Bearer " + other["token"]}
            response = await client.post(IMAGE_QUEUE, json={"model": "test-image", "prompt": "test"}, headers=owner)
            assert response.status_code == 202
            identifier = response.json()["id"]
            await box.media.jobs[identifier].task
            path = "/v1/artifacts/" + identifier
            assert (await client.get(path, headers=stranger)).status_code == 404
            assert (await client.get(path, headers=owner)).content == b"PNG"
            cancelled = await client.delete("/v1/jobs/" + identifier, headers=owner)
            assert cancelled.json()["status"] == "cancelled"
            assert (await client.get(path, headers=owner)).status_code == 404
            assert not list(box.media.directory.iterdir())
    asyncio.run(verify())


def test_pause_and_embedding_auto_mode(box):
    profile = box.config.profiles["test-embed"]
    assert box.scheduler.mode(profile, "auto", 1) == "cpu"
    assert box.scheduler.mode(profile, "auto", 16) == "gpu"
    asyncio.run(box.scheduler.hold("test", True))
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    response = client.get("/health")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "15"


def test_mcp_lists_both_tools(box):
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    reply = client.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert {tool["name"] for tool in reply.json()["result"]["tools"]} == {"duckduckgo_search", "fetch"}
    request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "fetch", "arguments": {"url": "http://127.0.0.1:8080"}}}
    assert client.post(MCP, json=request).json()["result"]["isError"]
    fetch_only = client.post(MCP_FETCH, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert [tool["name"] for tool in fetch_only.json()["result"]["tools"]] == ["fetch"]


def test_web_result_budgets_apply_to_http_and_mcp(box, monkeypatch):
    from box import web_limits, web_tools

    url = "https://example.com/"
    text = 'à 🐈 " \\ ' * 500
    box.config.settings.web_result_max_bytes = 768

    async def search(*args, **kwargs):
        return [{"url": url + str(i), "title": "Source", "snippet": text, "provider": "test"} for i in range(3)]

    async def fetch(url, max_length, start_index):
        end = start_index + max_length
        return {"url": url, "text": text[start_index:end],
                "next_start_index": end if end < len(text) else None}

    monkeypatch.setattr(web_tools, "search", search)
    monkeypatch.setattr(web_tools, "fetch", fetch)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))

    def mcp(name, args):
        reply = client.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": name, "arguments": args}}).json()
        return json.loads(reply["result"]["content"][0]["text"])

    args = {"query": "example", "max_result_bytes": 1000}
    results = client.post("/v1/search", json=args).json()["results"]
    assert results == mcp("duckduckgo_search", args)
    assert len(results) == 3 and web_limits.size(results) <= 768
    assert all(0 < len(row["snippet"]) < len(text) for row in results)
    args = {"url": url, "max_result_bytes": 300}
    first = client.post("/v1/fetch", json=args).json()
    assert first == mcp("fetch", args) and web_limits.size(first) <= 300
    index = first["next_start_index"]
    assert index == len(first["text"]) > 0
    second = client.post("/v1/fetch", json={**args, "start_index": index}).json()
    assert first["text"] + second["text"] == text[:second["next_start_index"]]
    assert client.post("/v1/search", json={"query": "x", "max_result_bytes": True}).status_code == 400


def test_chat_web_sources_fit_the_configured_and_remaining_budget(box, monkeypatch):
    from box import hosted_search, web_limits, web_tools

    box.config.settings.web_context_max_bytes = 1024
    url = "https://example.com/"
    calls = []
    upstream = []
    prompt_tokens = 23000
    tool_call = {"id": "web_1", "type": "function",
                 "function": {"name": hosted_search.NAME, "arguments": '{"query":"example"}'}}

    async def search(*args):
        calls.append("search")
        return [{"title": "Source", "url": url, "snippet": "é" * 8000, "provider": "test"}]

    async def fetch(url):
        return {"url": url, "text": "é" * 1500, "next_start_index": None}

    async def relay(_profile, _mode, _route, *, data, **kwargs):
        upstream.append(data)
        if hosted_search.TOOL in data.get("tools", []) and data["messages"][-1]["role"] == "user":
            message = {"role": "assistant", "tool_calls": [tool_call]}
            return JSONResponse({"choices": [{"message": message, "finish_reason": "tool_calls"}],
                                 "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 20}})
        return JSONResponse({"choices": [{"message": {"content": "Done"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(web_tools, "search", search)
    monkeypatch.setattr(web_tools, "fetch", fetch)
    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    body = {"model": "test-text", "messages": [{"role": "user", "content": "Find the source"}], "max_tokens": 400}
    eager = client.post(CHAT, json={**body, "web_search_options": {"mode": "always", "max_result_bytes": 512}})
    assert eager.status_code == 200
    assert web_limits.size(json.loads(upstream[-1]["messages"][-1]["content"].split("\n\n")[1])) <= 512
    auto = client.post(CHAT, json={**body, "web_search_options": {"mode": "auto"}})
    assert auto.status_code == 200
    result = json.loads(upstream[-1]["messages"][-1]["content"].split("Results: ")[-1])
    assert 400 < web_limits.size(result) <= 664
    prompt_tokens = 24200
    tight = client.post(CHAT, json={**body, "web_search_options": {"mode": "auto"}})
    assert tight.status_code == 200 and tight.json()["web_search_status"] == "failed"
    assert len(calls) == 2 and upstream[-1]["messages"] == body["messages"] and upstream[-1]["tools"] == []


@pytest.mark.parametrize("route,stream", [(CHAT, False), (CHAT, True), ("/v1/responses", False), ("/v1/responses", True)])
def test_context_overflow_reaches_openai_clients(box, monkeypatch, route, stream):
    from types import SimpleNamespace

    async def server(*_args):
        return SimpleNamespace(url="http://engine", trace=None)

    def reject(_request):
        return httpx.Response(400, json={"error": {
            "message": "request exceeds the context window: prompt (68023 tokens) leaves no room "
                       "to answer in the context (65536); private upstream details",
            "type": "invalid_request_error",
        }})

    async def verify():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(reject)) as worker,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000)),
                              base_url="http://127.0.0.1") as client,
        ):
            monkeypatch.setattr(box.scheduler, "server", server)
            monkeypatch.setattr(box.api, "client", worker)
            inputs = {"messages": [{"role": "user", "content": "test"}]} if route == CHAT else {"input": "test"}
            response = await client.post(route, json={"model": "test-text", "stream": stream, **inputs})
            assert response.status_code == (200 if stream else 400)
            assert "private upstream details" not in response.text
            if stream:
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
                error = events[-1]["response"]["error"] if route != CHAT else events[-1]["error"]
                if route != CHAT:
                    assert events[-1]["type"] == "response.failed"
            else:
                error = response.json()["error"]
            assert error["code"] == "context_length_exceeded"
            assert error["prompt_tokens"] == 68023 and error["context_length"] == 65536

    asyncio.run(verify())


def test_reject_remote_vision_url(box):
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    message = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/image"}}]}
    response = client.post(CHAT, json={"model": "test-text", "messages": [message]})
    assert response.status_code == 400


def test_transcription_uses_a_separate_budget_and_closes_the_upload(box, monkeypatch):
    profile = box.config.profiles["test-text"].model_copy(update={"id": "test-asr", "kind": "stt"})
    box.config.profiles[profile.id] = profile
    settings = box.config.settings.model_dump()
    settings.update(request_limit_mib=1, stt_request_limit_mib=2)
    box.config.save_settings(settings)
    uploads = []

    async def relay(_profile, _mode, _route, *, multipart, **kwargs):
        uploaded = multipart[0]["file"][1]
        uploads.append(uploaded)
        assert uploaded.read(4) == b"RIFF"
        staging = list(box.media.input_directory.glob("inference-box-input-*"))
        assert len(staging) == 1
        assert uploaded._rolled
        if sys.platform == "win32":
            assert [str(path) for path in staging[0].iterdir()] == [uploaded.name]
        uploaded.seek(0, 2)
        assert uploaded.tell() > 2**20
        return JSONResponse({"text": "Test"})

    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    response = client.post(TRANSCRIBE, data={"model": profile.id},
                           files={"file": ("sample.wav", b"RIFF" + b"x" * (2**20 + 1), "audio/wav")})
    assert response.json() == {"text": "Test"} and uploads[0].closed
    assert not list(box.media.input_directory.iterdir())
    response = client.post(TRANSCRIBE, data={"model": profile.id},
                           files={"file": ("long.wav", b"x" * (2 * 2**20), "audio/wav")})
    assert response.status_code == 413 and len(uploads) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_opencodex_compaction_recovers_from_an_oversized_browser_dump(box, monkeypatch, stream):
    from types import SimpleNamespace

    from box import compaction

    captures = []
    browser_dump = "PAGE TITLE\n" + ("⛺ URL navigation snapshot " * 4800) + "\nRESULT TAIL"
    original_user = {"role": "user", "content": "Keep this user instruction intact."}
    call = {"role": "assistant", "tool_calls": [{"id": "browser_1", "type": "function",
                                                "function": {"name": "browser", "arguments": "{}"}}]}
    tool = {"role": "tool", "tool_call_id": "browser_1", "content": browser_dump}
    last = {"role": "user", "content": [{"type": "text", "text": compaction.CHECKPOINT + " Summarize."}]}

    async def server(*_args):
        return SimpleNamespace(url="http://engine", trace=None)

    def upstream(request):
        payload = json.loads(request.content)
        captures.append(payload)
        messages = payload["messages"]
        assert messages[0] == original_user and messages[1] == call and messages[3] == last
        assert messages[2]["tool_call_id"] == tool["tool_call_id"] and not payload.get("tools")
        text = messages[2]["content"]
        if len(captures) == 1:
            assert text == browser_dump
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "context_length": 24576}})
        limit = 4096 if len(captures) == 2 else 1024
        assert len(text.encode("utf-8")) <= limit
        assert text.startswith("PAGE TITLE") and text.endswith("RESULT TAIL")
        assert "Middle of tool output omitted" in text
        if len(captures) == 2:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "context_length": 24576}})
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text='data: {"choices":[{"delta":{"content":"Checkpoint"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "Checkpoint"}, "finish_reason": "stop"}]})

    async def verify():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as worker,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000)),
                              base_url="http://127.0.0.1") as client,
        ):
            monkeypatch.setattr(box.scheduler, "server", server)
            monkeypatch.setattr(box.api, "client", worker)
            response = await client.post(CHAT, json={"model": "test-text", "stream": stream,
                                                    "messages": [original_user, call, tool, last]})
            assert response.status_code == 200 and "Checkpoint" in response.text
            assert len(captures) == 3 and "context_length_exceeded" not in response.text

    asyncio.run(verify())
    assert tool["content"] == browser_dump


def test_compaction_recovery_is_scoped_and_uses_aggregate_budget():
    from box import compaction

    large = "α" * 8000
    results = [{"role": "tool", "tool_call_id": str(i), "content": large} for i in range(10)]
    last = {"role": "user", "content": "Continue from that result."}
    assert not compaction.is_checkpoint({"messages": [*results, last]})
    assert not compaction.is_checkpoint({"tools": [{"type": "function"}],
                                         "messages": [*results, {**last, "content": compaction.CHECKPOINT}]})
    data = compaction.fit_tool_outputs({"messages": [*results, last]}, 4096, 32768)
    assert [row["tool_call_id"] for row in data["messages"][:-1]] == [str(i) for i in range(10)]
    assert sum(len(row["content"].encode("utf-8")) for row in data["messages"][:-1]) <= 8192
    assert data["messages"][-1] == last


@pytest.mark.parametrize("stream", [False, True])
def test_oversized_checkpoint_summarizes_blocks_and_keeps_recent_turn(box, monkeypatch, stream):
    from types import SimpleNamespace

    from box.compaction import BLOCK_PROMPT, CHECKPOINT

    settings = box.config.settings.model_dump()
    settings.update(compaction_retry_order="blocks", compaction_wider_enabled=True,
                    compaction_wider_profile="test-text-64k")
    box.config.save_settings(settings)
    instruction = {"role": "developer", "content": "Preserve the user's approval constraints."}
    old = {"role": "user", "content": "Original request."}
    dump = {"role": "tool", "tool_call_id": "large_read",
            "content": "BEGIN\n" + "è🙂" * 6500 + "\nEND"}
    recent = {"role": "user", "content": "Keep all changes in the staging copy only."}
    checkpoint = {"role": "user", "content": CHECKPOINT + " Summarize."}
    source = [instruction, old, dump, recent, checkpoint]
    blocks, contexts = [], []
    rejected = False

    async def server(profile, _mode):
        contexts.append(profile.context)
        return SimpleNamespace(url="http://engine", trace=None)

    def upstream(request):
        nonlocal rejected
        data = json.loads(request.content)
        rows = data["messages"]
        overflow = {"error": {"code": "context_length_exceeded", "context_length": 24576}}
        if rows == source:
            return httpx.Response(400, json=overflow)
        if rows[0]["content"] == BLOCK_PROMPT:
            assert data["stream"] is False and data["max_tokens"] == 768 and not data.get("tools")
            step = json.loads(rows[1]["content"])
            if not rejected:
                # The engine can still reject a conservative byte estimate.
                rejected = True
                return httpx.Response(400, json=overflow)
            assert step["notes"] == (f"Notes {len(blocks)}" if blocks else "")
            blocks.append(step["archive"])
            return httpx.Response(200, json={"choices": [{"message": {"content": f"Notes {len(blocks)}"}}]})

        assert rows[0] == instruction
        assert rows[1]["content"].endswith(f"Notes {len(blocks)}")
        assert rows[2:] == [recent, checkpoint]
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text='data: {"choices":[{"delta":{"content":"Final checkpoint"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "Final checkpoint"}}]})

    async def verify():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as worker,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000)),
                              base_url="http://127.0.0.1") as client,
        ):
            monkeypatch.setattr(box.scheduler, "server", server)
            monkeypatch.setattr(box.api, "client", worker)
            response = await client.post(CHAT, json={"model": "test-text", "messages": source, "stream": stream})
            assert response.status_code == 200 and "Final checkpoint" in response.text

    asyncio.run(verify())
    assert rejected and len(blocks) >= 3 and set(contexts) == {24576}
    assert [json.loads(row) for row in "".join(blocks).splitlines()] == [old, dump]


@pytest.mark.parametrize(("trim", "order", "outcome", "expected"), [
    (False, "wider", "wide", [(24576, 9000), (65536, 9000)]),
    (True, "trim", "wide", [(24576, 9000), (24576, 4096), (24576, 1024), (65536, 9000)]),
    (True, "wider", "combined", [(24576, 9000), (65536, 9000), (65536, 4096)]),
    (True, "wider", "load_failed", [(24576, 9000), (24576, 4096)]),
    (False, "wider", "restricted", [(24576, 9000)]),
    (False, "wider", "disabled", [(24576, 9000)]),
    (True, "wider", "other_error", [(24576, 9000)]),
])
def test_compaction_wider_profile_respects_order_and_access(box, monkeypatch, trim, order, outcome, expected):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from box.compaction import CHECKPOINT

    settings = box.config.settings.model_dump()
    settings.update(compaction_trim_enabled=trim, compaction_wider_enabled=outcome != "disabled",
                    compaction_wider_profile="test-text-64k", compaction_retry_order=order,
                    model_overrides={"test-text-64k": {"enabled": False}})
    box.config.save_settings(settings)
    auth = {}
    if outcome == "restricted":
        key = issue_key(box.config, "original only", ["test-text"], [CHAT], "exact")
        auth["Authorization"] = "Bearer " + key["token"]
    tool = {"role": "tool", "tool_call_id": "browser_1", "content": "x" * 9000}
    checkpoint = {"role": "user", "content": CHECKPOINT + " Summarize."}
    chat = {"model": "test-text", "messages": [tool, checkpoint]}
    attempt = []

    async def server(profile, _mode):
        if profile.context == 65536 and outcome == "load_failed":
            raise HTTPException(503, "Worker failed to load")
        return SimpleNamespace(url=f"http://engine/{profile.context}", trace=None)

    def upstream(request):
        context = int(request.url.path.split("/")[1])
        payload = json.loads(request.content)
        length = len(payload["messages"][0]["content"].encode("utf-8"))
        attempt.append((context, length))
        assert payload["messages"][-1] == checkpoint and not payload.get("tools")
        if outcome == "other_error":
            return httpx.Response(400, json={"error": {"message": "Invalid parameter"}})
        if ((outcome == "wide" and context == 65536)
                or (outcome == "combined" and context == 65536 and length == 4096)
                or (outcome == "load_failed" and length == 4096)):
            return httpx.Response(200, json={"choices": [{"message": {"content": "Checkpoint"}}]})
        return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "context_length": context}})

    async def verify():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as worker,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000)),
                              base_url="http://127.0.0.1") as client,
        ):
            monkeypatch.setattr(box.scheduler, "server", server)
            monkeypatch.setattr(box.api, "client", worker)
            listed = await client.get("/v1/models")
            assert "test-text-64k" not in {record["id"] for record in listed.json()["data"]}
            direct = await client.post(CHAT, json={**chat, "model": "test-text-64k"})
            assert direct.status_code == 404
            response = await client.post(CHAT, json=chat, headers=auth)
            assert response.status_code == (200 if outcome in {"wide", "combined", "load_failed"} else 400)
            if outcome in {"restricted", "disabled"}:
                assert response.json()["error"]["code"] == "context_length_exceeded"
            assert attempt == expected

    asyncio.run(verify())


@pytest.mark.parametrize(("stream", "enabled", "restricted", "success"), [
    (True, True, False, True),
    (False, True, False, True),
    (True, False, False, False),
    (True, True, True, False),
])
def test_ordinary_overflow_retries_once_on_same_model(box, monkeypatch, stream, enabled, restricted, success):
    from types import SimpleNamespace

    settings = box.config.settings.model_dump()
    settings.update(compaction_wider_enabled=True, compaction_wider_profile="test-text-64k",
                    chat_wider_on_context_overflow=enabled)
    box.config.save_settings(settings)
    headers = {}
    if restricted:
        key = issue_key(box.config, "32K only", ["test-text"], [CHAT], "exact")
        headers["Authorization"] = "Bearer " + key["token"]

    messages = [{"role": "user", "content": "Continue from the previous tool response."}]
    tools = [{"type": "function", "function": {"name": "find_record", "parameters": {"type": "object"}}}]
    calls = []

    async def server(profile, _mode):
        assert profile.id == "test-text"
        assert int(profile.command[-1]) == profile.context
        return SimpleNamespace(url=f"http://engine/{profile.context}", trace=None)

    def upstream(request):
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if request.url.path.startswith("/24576/"):
            return httpx.Response(400, json={"error": {
                "code": "context_length_exceeded", "context_length": 24576, "prompt_tokens": 29000}})
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text='data: {"choices":[{"delta":{"content":"Resumed"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "Resumed"}}]})

    async def verify():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as worker,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000)),
                              base_url="http://127.0.0.1") as client,
        ):
            monkeypatch.setattr(box.scheduler, "server", server)
            monkeypatch.setattr(box.api, "client", worker)
            response = await client.post(CHAT, headers=headers, json={
                "model": "test-text", "messages": messages, "tools": tools, "stream": stream,
                "web_search_options": {"mode": "off"}, "max_tokens": 128,
            })
            assert ("Resumed" if success else "context_length_exceeded") in response.text

    asyncio.run(verify())
    assert len(calls) == (2 if success else 1)
    if success:
        assert calls[1][0].startswith("/65536/")
        assert calls[1][1] == calls[0][1]
    assert calls[0][1]["messages"] == messages and calls[0][1]["tools"] == tools


def test_context_selection_is_per_key(box):
    settings = box.config.settings.model_dump()
    settings.update(custom_model="test-text", custom_context=24576, model_aliases={"chat": "test-text"})
    box.config.save_settings(settings)
    first = issue_key(box.config, "first", ["test-text"], [CHAT, CONTEXT])
    second = issue_key(box.config, "second", ["test-text"], [CHAT, CONTEXT])
    client = TestClient(box.api.app, base_url="http://127.0.0.1")
    one = {"Authorization": "Bearer " + first["token"]}
    two = {"Authorization": "Bearer " + second["token"]}
    assert client.put(CONTEXT, json={"context_length": 32768}, headers=one).status_code == 200
    assert client.put(CONTEXT, json={"context_length": 32769}, headers=one).status_code == 400
    assert client.get("/v1/models/custom", headers=one).json()["context_length"] == 32768
    assert client.get("/v1/models/custom", headers=two).json()["context_length"] == 24576
    assert client.get("/v1/models/chat", headers=two).json()["virtual"]
    assert client.get("/models?type=image", headers=two).json()["data"] == []


def test_reasoning_is_translated_to_engine_budget(box):
    from box.security import Principal
    profile = box.config.profiles["test-text"]
    data, _, _ = asyncio.run(box.api.llm_data(profile,
        {"messages": [{"role": "user", "content": "test"}], "reasoning_effort": "low"},
        Principal("test"), CHAT))
    assert data["reasoning_budget_tokens"] == 128
    assert data["chat_template_kwargs"]["enable_thinking"] is True


def test_xhigh_is_advertised_and_relayed_for_qwen4_strata(box, monkeypatch):
    profile = box.config.profiles["test-text"]
    relayed = []

    async def relay(_profile, _mode, _route, *, data, **_kwargs):
        relayed.append(data)
        return JSONResponse({"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    model = "test-text-16k"
    data = {"model": model, "messages": [{"role": "user", "content": "Test"}]}
    assert client.post(CHAT, json={**data, "reasoning_effort": "max"}).status_code == 400
    assert "xhigh" not in client.get(f"/v1/models/{model}").json()["reasoning_efforts"]

    monkeypatch.setattr(profile, "command", [*profile.command, "--engine", "strata"])
    monkeypatch.setattr(profile, "engine_config", {"arch": "qwen4exp_q4_lite"})
    assert client.get(f"/v1/models/{model}").json()["reasoning_efforts"] == ["none", "low", "medium", "high", "xhigh"]
    assert client.post(CHAT, json={**data, "reasoning_effort": "xhigh"}).status_code == 200
    assert relayed[-1]["reasoning_effort"] == "xhigh"
    assert relayed[-1]["reasoning_budget_tokens"] == 8192
    assert client.post("/v1/responses", json={"model": model, "input": "Test",
                       "reasoning": {"effort": "max"}, "reasoning_budget_tokens": 4096}).status_code == 200
    assert relayed[-1]["reasoning_effort"] == "xhigh"
    assert relayed[-1]["reasoning_budget_tokens"] == 4096


def test_loop_depth_and_reasoning_are_independent_on_dynamic_profiles(box, monkeypatch):
    from fastapi.responses import JSONResponse

    profile = box.config.profiles["test-text"]
    monkeypatch.setattr(profile, "command", [*profile.command, "--loop-passes", "3", "--loop-dynamic"])
    data = {"model": "test-text-16k", "messages": [{"role": "user", "content": "Test"}]}
    relayed = []

    async def relay(_profile, _mode, _route, *, data, **_kwargs):
        relayed.append(data)
        return JSONResponse({"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    assert client.post(CHAT, json={**data, "reasoning_effort": "medium-looped"}).status_code == 200
    assert relayed[-1]["loop_passes"] == 2 and relayed[-1]["reasoning_budget_tokens"] == 512
    assert client.post("/v1/responses", json={"model": data["model"], "input": "Test",
                       "reasoning": {"effort": "high"}, "loop_passes": 3}).status_code == 200
    assert relayed[-1]["loop_passes"] == 3 and relayed[-1]["reasoning_budget_tokens"] == 2048
    assert client.get("/v1/models/test-text-16k").json()["loop_passes"] == [1, 2, 3]
    assert client.post(CHAT, json={**data, "loop_passes": 4}).status_code == 400
    assert client.post(CHAT, json={**data, "reasoning_effort": "high-looped", "loop_passes": 1}).status_code == 400
    assert client.post(CHAT, json={**data, "reasoning_effort": "xhigh-looped"}).status_code == 400
    monkeypatch.setattr(profile, "command", [*profile.command, "--reasoning-effort-allow", "low,high,xhigh,off"])
    assert "xhigh-looped" in client.get("/v1/models/test-text-16k").json()["reasoning_efforts"]
    assert client.post(CHAT, json={**data, "reasoning_effort": "xhigh-looped"}).status_code == 200
    assert relayed[-1]["reasoning_effort"] == "xhigh" and relayed[-1]["loop_passes"] == 2
    monkeypatch.setattr(profile, "command", [arg for arg in profile.command if arg != "--loop-dynamic"])
    assert client.post(CHAT, json={**data, "reasoning_effort": "high-looped"}).status_code == 400


def test_hosted_web_search_uses_model_choice_and_preserves_chat_tools(box, monkeypatch):
    from fastapi.responses import JSONResponse, StreamingResponse
    from box import hosted_search, web_tools

    requests, workers, searches = [], [], []
    hosted = {"type": "function", "id": "call_web",
              "function": {"name": hosted_search.NAME, "arguments": '{"query":"chosen by model"}'}}
    external = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}

    async def sources(query, *_args):
        searches.append(query)
        return [{"url": "https://example.com/doc", "title": "Sample", "snippet": "Evidence"}]

    async def fetch(url):
        return {"url": url, "text": "Evidence"}

    async def relay(profile, mode, route, *, data, stream=False, **kwargs):
        requests.append(data)
        workers.append((profile.id, profile.context, mode))
        last = data["messages"][-1]
        offered = hosted_search.TOOL in data.get("tools", [])
        use_search = offered and last.get("content") == "Use the web"
        message = {"role": "assistant", "content": "Answer with evidence" if last["role"] == "tool" else "Direct answer"}
        reason = "stop"
        if use_search:
            message = {"role": "assistant", "tool_calls": [hosted]}
            reason = "tool_calls"
        usage = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
                 "prompt_tokens_details": {"cached_tokens": 11 if last["role"] == "tool" else 7}}
        if stream:
            async def events():
                yield hosted_search.sse({"id": "chunk", "choices": [{"index": 0, "delta": {"role": "assistant"}}]})
                delta = ({**message, "tool_calls": [{"index": 0, **hosted}]} if use_search else message).copy()
                delta.pop("role")
                yield hosted_search.sse({"id": "chunk", "choices": [{"index": 0, "delta": delta}]})
                yield hosted_search.sse({"id": "chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
                yield hosted_search.sse({"id": "chunk", "choices": [], "usage": usage})
                yield "data: [DONE]\n\n"
            return StreamingResponse(events(), media_type="text/event-stream")
        return JSONResponse({"choices": [{"message": message, "finish_reason": reason}], "usage": usage})

    monkeypatch.setattr(web_tools, "search", sources)
    monkeypatch.setattr(web_tools, "fetch", fetch)
    monkeypatch.setattr(box.api, "relay", relay)
    box.config.settings.statistics = box.config.settings.request_logging = True
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    data = {"model": "test-text-16k", "messages": [{"role": "user", "content": "Simple question"}]}
    assert client.post(CHAT, json=data).json()["choices"][0]["message"]["content"] == "Direct answer"
    assert searches == [] and hosted_search.TOOL in requests[-1]["tools"]

    data["messages"][0]["content"] = "Use the web"
    response = client.post(CHAT, json={**data, "stream": True, "stream_options": {"include_usage": True},
                                      "tools": [external], "web_search_options": {"mode": "auto"}})
    assert response.status_code == 200 and "Answer with evidence" in response.text
    assert "https://example.com/doc" in response.text and response.text.count("[DONE]") == 1
    assert "inference_box_web_search" not in response.text and '"total_tokens":32' in response.text
    assert searches == ["chosen by model"]
    assert requests[-2]["tools"] == [external, hosted_search.TOOL, hosted_search.OPEN_PAGE]
    assert requests[-1]["tools"] == requests[-2]["tools"]
    assert requests[-1]["messages"][:-2] == requests[-2]["messages"]
    assert '"cached_tokens":18' in response.text
    assert requests[-1]["messages"][-1]["tool_call_id"] == "call_web"
    assert workers[-2:] == [("test-text", 16384, workers[-1][2])] * 2

    responses = {"model": "test-text", "input": "Use the web", "tools": [{"type": "web_search"}]}
    result = client.post("/v1/responses", json={**responses, "tool_choice": {"type": "web_search"}}).json()
    assert result["output"][0]["type"] == "web_search_call"
    assert result["output"][0]["action"]["query"] == "chosen by model"
    assert result["output"][1]["content"][0]["text"] == "Answer with evidence"
    assert result["usage"]["input_tokens_details"] == {"cached_tokens": 18}
    assert requests[-2]["tool_choice"]["function"]["name"] == hosted_search.NAME
    assert client.post("/v1/responses", json={**responses, "tool_choice": "none"}).json()["output"][0]["type"] == "message"
    assert len(searches) == 2

    box.config.settings.chat_web_search = "always"
    assert client.post(CHAT, json=data).json()["citations"] == ["https://example.com/doc"]
    assert searches[-1] == "Use the web"
    assert client.post(CHAT, json={**data, "web_search_options": {"mode": "off"}}).status_code == 200
    assert len(searches) == 3

    box.config.settings.chat_web_search = "off"
    assert client.post(CHAT, json=data).status_code == 200
    assert client.post(CHAT, json={**data, "web_search_options": {"mode": "auto"}}).status_code == 403
    assert client.post(CHAT, json={**data, "web_search_options": {"mode": "always"}}).status_code == 403
    assert client.post("/v1/responses", json=responses).status_code == 403
    assert len(searches) == 3

    model_stats = box.monitoring.activity(24, "all", "test-text", "llm")["summary"]
    assert model_stats["requests"] == 0
    assert model_stats["web_search_calls"] == model_stats["web_fetch_calls"] == 3
    logs = box.monitoring.recent_logs(24, "all", "test-text", "llm")
    assert {row["operation"] for row in logs} == {"web_search", "web_fetch"}
    assert sorted([sum(row["request_id"] == reference for row in logs)
                   for reference in {row["request_id"] for row in logs}]) == [2, 2, 2]
    assert "chosen by model" not in str(logs) and "example.com" not in str(logs)


def test_hosted_open_page_and_fetch_permissions(box, monkeypatch):
    from fastapi.responses import JSONResponse, StreamingResponse
    from box import hosted_search, web_tools

    url = "https://example.com/sample"
    call = {"type": "function", "id": "call_page", "function": {"name": hosted_search.FETCH_NAME,
                                                               "arguments": json.dumps({"url": url})}}
    visits = []
    requests = []

    async def fetch(target, *_args):
        assert target == url
        visits.append(target)
        return {"url": target, "text": "Page content", "next_start_index": None}

    async def relay(_profile, _mode, _route, *, data, stream=False, **_kwargs):
        requests.append(data)
        hosted = hosted_search.OPEN_PAGE in data.get("tools", [])
        if not hosted:
            assert "Page content" in data["messages"][-1]["content"]
        message = {"tool_calls": [call]} if hosted else {"content": "Page read"}
        finish = "tool_calls" if hosted else "stop"
        if not stream:
            return JSONResponse({"choices": [{"message": message, "finish_reason": finish}]})

        async def chunks():
            delta = {"tool_calls": [{"index": 0, **call}]} if hosted else message
            yield hosted_search.sse({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
            yield "data: [DONE]\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    monkeypatch.setattr(web_tools, "fetch", fetch)
    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    body = {"model": "test-text", "input": "Read " + url, "tools": [{"type": "web_search"}]}
    output = client.post("/v1/responses", json=body).json()["output"]
    assert output[0]["action"] == {"type": "open_page", "url": url}
    assert output[0]["status"] == "completed" and output[1]["content"][0]["text"] == "Page read"
    assert len(requests) == 3 and visits == [url]
    assert requests[0]["tools"] == requests[1]["tools"] and requests[2]["tools"] == []
    stream = client.post("/v1/responses", json={**body, "stream": True})
    assert '"type":"open_page"' in stream.text and "response.completed" in stream.text
    assert hosted_search.FETCH_NAME not in stream.text
    assert len(requests) == 6 and visits == [url, url]
    assert client.post("/v1/fetch", json={"url": url}).json()["text"] == "Page content"
    key = issue_key(box.config, "Chat only", [], [CHAT])
    assert client.post("/v1/fetch", json={"url": url},
                       headers={"Authorization": "Bearer " + key["token"]}).status_code == 403


def test_web_search_keeps_responses_stream_alive_and_reports_empty_answer(box, monkeypatch):
    from fastapi import HTTPException
    from fastapi.responses import StreamingResponse
    from box import hosted_search, media_mcp, web_tools

    calls = []
    answer_text = "The provider asked us to wait before searching again."

    async def rate_limited(*args):
        calls.append(1)
        await asyncio.sleep(.035)
        raise HTTPException(429, "Search rate limited", headers={"Retry-After": "75"})

    async def relay(_profile, _mode, _route, *, data, **_kwargs):
        is_followup = data["messages"][-1]["role"] == "tool"
        if is_followup:
            assert '"retry_after_seconds": 75' in data["messages"][-1]["content"]
            delta = {"content": answer_text} if len(calls) == 1 else {}
        else:
            call = {"index": 0, "type": "function", "id": "call_web",
                    "function": {"name": hosted_search.NAME, "arguments": '{"query":"test"}'}}
            delta = {"tool_calls": [call]}

        async def chunks():
            yield hosted_search.sse({"choices": [{"index": 0, "delta": delta,
                                    "finish_reason": "stop" if is_followup else "tool_calls"}]})
            yield "data: [DONE]\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    keepalive = media_mcp.keepalive
    monkeypatch.setattr(media_mcp, "keepalive", lambda chunks: keepalive(chunks, .005))
    monkeypatch.setattr(web_tools, "search", rate_limited)
    monkeypatch.setattr(box.api, "relay", relay)
    client = TestClient(box.api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    request = {"model": "test-text", "input": "Search the web", "stream": True,
               "tools": [{"type": "web_search"}]}
    completed = client.post("/v1/responses", json=request).text
    assert ": inference-box waiting" in completed and answer_text in completed
    assert "event: response.completed" in completed and '"status":"failed"' in completed
    empty = client.post("/v1/responses", json=request).text
    assert "event: response.failed" in empty and "returned no answer" in empty
    assert "event: response.completed" not in empty and len(calls) == 2


def test_context_for_each_model_is_independent_of_global_alias(box):
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    box.config.settings.custom_model = "test-text"
    box.config.settings.custom_context = 24576
    assert client.put(CONTEXT + "/test-text", json={"context_length": 8192}).status_code == 200
    assert client.get(CONTEXT + "/test-text-custom").json()["context_length"] == 8192
    assert client.get(CONTEXT).json()["context_length"] == 24576
    assert client.get("/v1/models/test-text-custom").json()["context_length"] == 8192
    assert client.get("/v1/models/test-text").json()["context_length"] == 24576


def test_virtual_context_presets_share_model_permissions_and_weights(box):
    key = issue_key(box.config, "test", ["test-text"], [CHAT])
    client = TestClient(box.api.app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer " + key["token"]}
    row = client.get("/v1/models/test-text-64k", headers=auth).json()
    assert row["context_length"] == 65536 and row["virtual"]
    profile, _ = box.config.resolve("test-text-64k")
    assert profile.id == "test-text" and profile.command[-1] == "65536"
    assert profile.assets == box.config.profiles["test-text"].assets


def test_admin_workbench_shares_catalog_and_media_jobs(box):
    client = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    client.auth = ("admin", "admin")
    assert "OCR" in client.get("/playground").text
    headers = {"X-Inference-Box": "settings", "X-Playground-Method": "GET"}
    assert client.post("/playground/bridge/v1/catalog", headers=headers).status_code == 200
    assert client.post("/playground/bridge/manage/data", headers=headers).status_code == 405
    assert client.post("/playground/bridge/v1/catalog").status_code == 403


def test_embedding_parts_accept_inline_media_and_reject_engine_file_references(box):
    from box.embeddings import embedding_data

    content = {"content": [
        {"type": "text", "text": "test"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgphYmNk"}},
    ]}
    assert embedding_data({"input": ["test", content]}, ["text", "image"])["input"][1] == content
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    for payload in ({"prompt": "test", "multi_modal_data": ["file:///C:/test.png"]}, content):
        reply = client.post(EMBEDDINGS, json={"model": "test-embed", "input": payload})
        assert reply.status_code == 400


def test_playground_preflight_is_limited_to_explicit_origins(box):
    client = TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    desktop = "http://127.0.0.1:8783"
    reply = client.options(CHAT, headers={"Origin": desktop, "Access-Control-Request-Method": "POST",
                                          "Access-Control-Request-Headers": "Authorization, Content-Type",
                                          "Access-Control-Request-Private-Network": "true"})
    assert reply.headers["access-control-allow-origin"] == desktop
    assert reply.headers["access-control-allow-private-network"] == "true"
    assert client.post(CHAT, headers={"Origin": "https://unrelated.example"}, json={}).status_code == 403
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert client.post(MCP_FETCH, headers={"Origin": desktop}, json=request).status_code == 200
    assert client.post(MCP_FETCH, headers={"Origin": "https://unrelated.example"}, json=request).status_code == 403


@pytest.mark.parametrize("origin", ["https://localhost", "http://localhost", "capacitor://localhost"])
def test_mobile_webview_can_read_openai_catalog_from_lan(box, origin):
    models = "/v1/models"
    address = "http://192.168.10.1:8780"
    lan = TestClient(box.api.app, client=("192.168.10.77", 34000), base_url=address)
    outside = TestClient(box.api.app, client=("100.82.25.88", 34000), base_url=address)
    tunnel = TestClient(API(box, strict=True).app, client=("127.0.0.1", 34000), base_url="https://box.example")
    headers = {"Origin": origin, "Authorization": "Bearer local"}
    preflight = {"Origin": origin, "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "authorization,content-type",
                 "Access-Control-Request-Private-Network": "true"}

    reply = lan.options(models, headers=preflight)
    assert reply.status_code == 200 and reply.headers["access-control-allow-origin"] == origin
    result = lan.get(models, headers=headers)
    assert result.status_code == 200 and result.headers["access-control-allow-origin"] == origin
    assert any(model["id"] == "test-text" for model in result.json()["data"])
    assert lan.get(models, headers={**headers, "Authorization": "Bearer"}).status_code == 200
    assert lan.get(models, headers={**headers, "Authorization": "Bearer invalid"}).status_code == 401
    assert lan.get(models, headers={**headers, "Host": "external.example"}).status_code == 403
    assert outside.options(models, headers=preflight).status_code == 403
    assert outside.get(models, headers={**headers, "X-Forwarded-For": "192.168.10.77"}).status_code == 403
    assert tunnel.options(models, headers=preflight).status_code == 403
    assert tunnel.get(models, headers=headers).status_code == 403


def test_create_named_context_and_limit_key_to_exact_models(box):
    from box.security import Principal
    admin = TestClient(admin_app(box), base_url="http://127.0.0.1", client=("127.0.0.1", 34000))
    admin.auth = ("admin", "admin")
    write = {"X-Inference-Box": "settings"}
    profile_url = "/manage/profiles/test-text"
    sample = admin.get(profile_url).json()
    command = [*sample["config"]["command"], "--threads", "4"]
    variants = [
        {"id": "meeting-long", "title": "Minute di riunione", "context": 47719},
        {"id": "not-published", "context": 60000, "enabled": False},
    ]
    edited = {"revision": sample["revision"], "command": command, "context_variants": variants}
    assert admin.put(profile_url, json=edited).status_code == 403
    assert admin.put(profile_url, json=edited, headers=write).status_code == 200
    assert admin.put(profile_url, json=edited, headers=write).status_code == 409
    assert admin.put("/manage/aliases", json={"minutes": "meeting-long"}, headers=write).status_code == 200

    allowed = ["meeting-long", "minutes", "test-embed-cpu"]
    created = admin.post("/manage/keys", headers=write, json={"label": "exact",
                         "models": allowed, "endpoints": [CHAT, EMBEDDINGS], "model_scope": "exact"})
    assert created.status_code == 200
    bearer = {"Authorization": "Bearer " + created.json()["token"]}
    api = TestClient(box.api.app, base_url="http://127.0.0.1")
    rows = api.get("/v1/catalog", headers=bearer).json()["data"]
    assert {row["id"] for row in rows} == set(allowed)
    assert api.get("/v1/models/meeting-long", headers=bearer).json()["context_length"] == 47719
    assert api.get("/v1/models/test-embed-cpu", headers=bearer).json()["devices"] == ["cpu"]
    assert api.post(CHAT, headers=bearer, json={"model": "test-text", "messages": []}).status_code == 403
    assert api.post(CHAT, headers=bearer, json={"model": "minutes", "context_length": 60000}).status_code == 400
    assert api.post(EMBEDDINGS, headers=bearer, json={"model": "test-embed-gpu", "input": "text"}).status_code == 403
    worker, device = box.api.model({"model": "test-embed-cpu", "device": "gpu"},
                                   Principal("demo", ("test-embed-cpu",), (EMBEDDINGS,), "exact"),
                                   EMBEDDINGS, ("embeddings",))
    assert worker.id == "test-embed" and device == "cpu"
    loaded = Configuration(box.config.base, box.config.root, box.config.profile_path)
    fixed, _ = loaded.resolve("minutes")
    assert fixed.context == 47719 and fixed.command[-2:] == ["--threads", "4"]
    assert loaded.resolve("not-published") == (None, None)
    model_names = {row["id"]: row for row in admin.get("/manage/data").json()["models"]}
    assert model_names["not-published"]["enabled"] is False
    assert {"test-embed-auto", "test-embed-cpu", "test-embed-gpu"} <= model_names.keys()


def test_bonsai_release_uses_one_recipe_and_keeps_old_ids(tmp_path):
    cfg = Configuration(tmp_path, tmp_path, None)
    assert "bonsai-24k" in cfg.profiles and "bonsai-16k" not in cfg.profiles
    base = cfg.profiles["bonsai-24k"]
    names = {row.id: row for row in base.fixed_contexts()}
    assert set(names) == {"bonsai-16k", "bonsai-32k", "bonsai-64k"}
    previous, _ = cfg.resolve("bonsai-16k")
    assert previous.id == "bonsai-16k" and previous.context == 16384
    assert previous.assets == base.assets
    assert cfg.resolve("bonsai-64k") == (None, None)
    assert cfg.profiles["bonsai-9b"].context_aliases()["bonsai-9b-96k"] == 98304
    assert cfg.profiles["gemma-e4b"].context_aliases()["gemma-e4b-96k"] == 98304
    assert cfg.profiles["flux2-klein"].enabled


def test_admin_lists_active_listener_urls_and_only_api_tunnel(box, monkeypatch):
    import ipaddress
    from types import SimpleNamespace

    from box import addresses

    monkeypatch.setattr(addresses, "local_addresses", lambda: {
        ipaddress.IPv4Address("192.168.56.1"), ipaddress.IPv4Address("192.168.1.50"),
        ipaddress.IPv4Address("100.82.25.88")})
    monkeypatch.setattr(addresses, "default_route_address", lambda: ipaddress.IPv4Address("192.168.1.50"))
    monkeypatch.setattr(addresses.socket, "gethostname", lambda: "WORKSTATION-PC")
    box.config.startup.api_host = "0.0.0.0"
    box.tunnel.urls = ["https://api.example.com"]
    box.tunnel.process = SimpleNamespace(returncode=None)
    with TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1") as client:
        state = client.get("/manage/data", auth=("admin", "admin")).json()
        box.tunnel.process.returncode = 0
        assert client.get("/manage/data", auth=("admin", "admin")).json()["tunnel"]["urls"] == []
    assert [row["url"] for row in state["addresses"]["api"]] == [
        "http://192.168.1.50:8780", "http://192.168.56.1:8780", "http://workstation-pc:8780",
        "http://100.82.25.88:8780",
        "http://127.0.0.1:8780"]
    assert state["addresses"]["settings"][0]["url"] == "http://127.0.0.1:8781"
    assert state["tunnel"]["urls"] == ["https://api.example.com"]


def test_read_cloudflare_urls_from_process_output():
    from box.cloud_routes import reported_urls

    rules = [
        {"hostname": "one.example.net", "service": "http://127.0.0.1:8782"},
        {"hostname": "two.example.net", "service": "http://localhost:8782/"},
        {"hostname": "admin.example.net", "service": "http://127.0.0.1:8781"},
        {"hostname": "other.example.net", "service": "http://somewhere:8782"},
        {"hostname": "*.example.net", "service": "http://127.0.0.1:8782"},
        {"hostname": "path.example.net", "service": "http://127.0.0.1:8782", "path": "^/v1"},
        {"service": "http_status:404"},
    ]
    doc = json.dumps({"ingress": rules})
    expected = ["https://one.example.net", "https://two.example.net"]
    assert reported_urls('2026-12-06T20:01:00Z INF Updated to new configuration config=' + json.dumps(doc)
                         + " version=1", "named", 8782) == expected
    assert reported_urls(json.dumps({"message": "Updated to new configuration", "config": doc}), "named", 8782) == expected
    assert reported_urls("INF Updated to new configuration config=" + json.dumps({"ingress": []}), "named", 8782) == []
    assert reported_urls("INF Updated to new configuration config=bad", "named", 8782) is None
    assert reported_urls("INF Requesting new quick Tunnel on trycloudflare.com", "quick", 8782) is None
    assert reported_urls("INF | https://friendly-water.trycloudflare.com |", "quick", 8782) == [
        "https://friendly-water.trycloudflare.com"]


def test_media_mcp_requires_remote_bearer_and_keeps_scope(box):
    from box.media_mcp import PATH

    box.config.settings.auth_required = False
    outside = TestClient(box.api.app, client=("100.82.25.88", 34000))
    strict = TestClient(API(box, strict=True).app, client=("127.0.0.1", 34000))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "help", "arguments": {}}}
    assert outside.post(PATH, json=call, headers={"X-Forwarded-For": "192.168.1.4"}).status_code == 401
    assert strict.post(PATH, json=call).status_code == 401
    key = issue_key(box.config, "images via MCP", ["test-image"], [PATH])
    auth = {"Authorization": "Bearer " + key["token"]}
    response = outside.post(PATH, json=call, headers=auth)
    assert response.status_code == 200
    assert "test-image" in response.text and "test-text" not in response.text and "test-embed" not in response.text
    listed = outside.post(PATH, json={**call, "method": "tools/list"}, headers=auth).json()["result"]["tools"]
    assert "image" in {tool["name"] for tool in listed}
    assert "embeddings" not in {tool["name"] for tool in listed}
    assert outside.post(IMAGE_QUEUE, json={"model": "test-image", "prompt": "test"}, headers=auth).status_code == 403


def test_responses_function_output_survives_turn_and_history_is_opt_in(box, monkeypatch):
    from fastapi.responses import JSONResponse

    seen = []

    async def chat(route, data, principal, endpoint):
        seen.append(data)
        if data["messages"][-1]["role"] == "tool":
            message = {"role": "assistant", "content": "The artifact is ready."}
        else:
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_media", "type": "function", "function": {"name": "image", "arguments": "{}"}}]}
        return JSONResponse({"choices": [{"message": message, "finish_reason": "stop"}]})

    monkeypatch.setattr(box.api, "chat", chat)
    with TestClient(box.api.app, client=("127.0.0.1", 34000), base_url="http://127.0.0.1") as client:
        seed = {"model": "test-text-custom", "input": "generate an image", "context_length": 32768,
                "tools": [{"type": "function", "name": "image", "parameters": {"type": "object"}}]}
        reply = client.post("/v1/responses", json=seed)
        assert reply.status_code == 200, reply.text
        auto = reply.json()
        assert auto["output"][0]["call_id"] == "call_media"
        supplied = {"type": "function_call_output", "call_id": "call_media", "output": "done"}
        assert client.post("/v1/responses", json={"previous_response_id": auto["id"], "input": [supplied]}).status_code == 404
        stored = client.post("/v1/responses", json={**seed, "store": True}).json()
        reply = client.post("/v1/responses", json={"previous_response_id": stored["id"], "input": [supplied], "stream": True})
        assert "event: response.completed" in reply.text and "The artifact is ready." in reply.text
        assert seen[-1]["context_length"] == 32768
        assert seen[-1]["messages"][1]["tool_calls"][0]["id"] == "call_media"
        assert seen[-1]["messages"][2] == {"role": "tool", "tool_call_id": "call_media", "content": "done"}


def test_responses_streams_reasoning_before_the_answer_finishes(box, monkeypatch):
    from fastapi.responses import StreamingResponse
    from box import media_mcp, responses_api
    from box.security import Principal

    async def verify():
        proceed = asyncio.Event()

        async def chat(_route, data, _principal, _endpoint):
            assert data["stream"] is True and data["reasoning_format"] == "deepseek"
            assert data["reasoning_effort"] == "low"

            async def engine():
                yield media_mcp.sse({"choices": [{"delta": {"reasoning_content": "Consider the options."}}]})
                await proceed.wait()
                yield media_mcp.sse({"choices": [{"delta": {"content": "Answer."}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24}})
                yield "data: [DONE]\n\n"

            return StreamingResponse(engine(), media_type="text/event-stream")

        monkeypatch.setattr(box.api, "chat", chat)
        response = await responses_api.request(box.api, Principal("client"),
            {"model": "test-text", "input": "A test", "reasoning": {"effort": "low"}, "stream": True},
            CHAT, "/v1/responses")
        observed = []
        try:
            while not any("reasoning_summary_text.delta" in line for line in observed):
                observed.append(await asyncio.wait_for(anext(response.body_iterator), 1))
            assert "Consider the options." in observed[-1] and not proceed.is_set()
            proceed.set()
            async for event in response.body_iterator:
                observed.append(event)
        finally:
            proceed.set()
            await response.body_iterator.aclose()
        completed = json.loads(observed[-1].splitlines()[1][6:])["response"]
        assert completed["status"] == "completed" and completed["usage"]["total_tokens"] == 24
        assert completed["output"][0]["summary"][0]["text"] == "Consider the options."
        assert completed["output"][1]["content"][0]["text"] == "Answer."
        assert any("response.output_text.delta" in event for event in observed)

    asyncio.run(verify())


def test_llm_waits_for_media_before_requesting_a_worker(box, monkeypatch):
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse

    async def verify():
        release = asyncio.Event()
        requested = asyncio.Event()
        identifier = "a" * 32

        async def media_work():
            await release.wait()
            job.status = "completed"

        job = SimpleNamespace(status="running", task=asyncio.create_task(media_work()))

        def owned(identifier_in_request, principal):
            assert identifier_in_request == identifier
            requested.set()
            return job

        async def relay(*args, **kwargs):
            assert job.status == "completed"
            return JSONResponse({"choices": [{"message": {"content": "Ready"}}]})

        monkeypatch.setattr(box.media, "owned", owned)
        monkeypatch.setattr(box.api, "relay", relay)
        transport = httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            response = asyncio.create_task(client.post(CHAT, json={
                "model": "test-text", "messages": [{"role": "user", "content": "Report the tool output"}],
                "wait_for_jobs": [identifier],
            }))
            try:
                await asyncio.wait_for(requested.wait(), 2)
                assert not response.done()
                assert box.scheduler.status()["queues"]["gpu"] == 0
            finally:
                release.set()
            assert (await asyncio.wait_for(response, 2)).json()["choices"][0]["message"]["content"] == "Ready"

    asyncio.run(verify())


def test_request_progress_through_web_queue_and_engine(box, monkeypatch):
    from fastapi.responses import JSONResponse

    from box import progress, web_tools

    async def verify():
        entered = asyncio.Event()
        launch = asyncio.Event()
        searched = asyncio.Event()
        release_search = asyncio.Event()
        generated = asyncio.Event()
        finish = asyncio.Event()

        async def search(*args):
            searched.set()
            await release_search.wait()
            return [{"title": "Source", "url": "https://example.net", "snippet": "Text"}]

        async def fetch(*args):
            return {"text": "Excerpt"}

        async def relay(profile, device, route, **kwargs):
            async with box.scheduler.slot(profile, device):
                progress.stage("loading")
                await launch.wait()
                trace = progress.current.get()
                trace.set("inference")
                progress.engine_line(trace, b"slot print_timing: prompt processing, n_tokens = 2304, progress = 0.53, t = 14.2 s")
                entered.set()
                await generated.wait()
                progress.engine_line(trace, b"slot print_timing: n_gen = 105, tg = 32.87 t/s, tg_3s = 40 t/s")
                await finish.wait()
                return JSONResponse({"choices": [{"message": {"content": "## Answer"}}]})

        monkeypatch.setattr(web_tools, "search", search)
        monkeypatch.setattr(web_tools, "fetch", fetch)
        monkeypatch.setattr(box.api, "relay", relay)
        identifier = "a" * 32
        path = "/v1/requests/" + identifier
        outsider = issue_key(box.config, "other principal", ["test-text"], [CHAT])
        transport = httpx.ASGITransport(app=box.api.app, client=("127.0.0.1", 34000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            profile = box.config.profiles["test-text"]
            async with box.scheduler.slot(profile, "gpu"):
                task = asyncio.create_task(client.post(CHAT, headers={"X-Inference-Request-ID": identifier}, json={
                    "model": "test-text", "messages": [{"role": "user", "content": "Search for secret query"}],
                    "web_search_options": {},
                }))
                await asyncio.wait_for(searched.wait(), 2)
                state = (await client.get(path)).json()
                assert state["phase"] == "web_search"
                assert "secret query" not in json.dumps(state)
                assert (await client.get(path, headers={"Authorization": "Bearer " + outsider["token"]})).status_code == 404
                release_search.set()
                for _ in range(50):
                    state = (await client.get(path)).json()
                    if state["phase"] == "queued":
                        break
                    await asyncio.sleep(.01)
                assert state["queue_position"] == 1
            for _ in range(50):
                state = (await client.get(path)).json()
                if state["phase"] == "loading":
                    break
                await asyncio.sleep(.01)
            assert state["phase"] == "loading"
            launch.set()
            await asyncio.wait_for(entered.wait(), 2)
            state = (await client.get(path)).json()
            assert state["phase"] == "prefill" and state["percent"] == 53 and state["prompt_tokens"] == 2304
            generated.set()
            for _ in range(50):
                state = (await client.get(path)).json()
                if state["phase"] == "generation":
                    break
                await asyncio.sleep(.01)
            assert state["generated_tokens"] == 105 and state["tokens_per_second"] == 32.87
            finish.set()
            response = await asyncio.wait_for(task, 2)
            assert response.headers["X-Inference-Request-ID"] == identifier
            state = (await client.get(path)).json()
            assert state["phase"] == "completed" and state["http_status"] == 200 and "web_fetch" in state["steps"]
            invalid = await client.post(CHAT, headers={"X-Inference-Request-ID": "invalid"}, json={})
            assert invalid.status_code == 400
            duplicate = await client.post(CHAT, headers={"X-Inference-Request-ID": identifier}, json={})
            assert duplicate.status_code == 409

    asyncio.run(verify())


def test_activity_filters_keys_and_measures_engine_throughput(box):
    box.config.settings.statistics = box.config.settings.request_logging = True
    box.config.settings.log_retention_days = 7
    monitor = box.monitoring
    key = issue_key(box.config, "Chatbox", ["test-text"], [CHAT])
    monitor.record(CHAT, "test-text", 200, 21, owner=key["id"], kind="llm", device="gpu",
                   usage={"prompt_tokens": 400, "completion_tokens": 60, "total_tokens": 460},
                   timings={"prompt_n": 200, "prompt_ms": 1000, "cache_n": 200, "predicted_n": 60, "predicted_ms": 3000},
                   queue_seconds=4, execution_seconds=17)
    monitor.record(CHAT, "test-text", 200, 3, owner=key["id"], kind="llm", device="gpu",
                   usage={"prompt_tokens": 200, "completion_tokens": 20},
                   timings={"prompt_n": 200, "prompt_ms": 2000, "predicted_n": 20, "predicted_ms": 1000},
                   execution_seconds=3)
    monitor.record(IMAGE_QUEUE, "test-image", 200, 50, owner="local:192.168.10.77", kind="image", device="gpu",
                   queue_seconds=6, execution_seconds=44)
    monitor.record(CHAT, "test-text", 503, 1, owner="local:100.82.25.88", kind="llm")
    admin = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    assert admin.get("/manage/activity").status_code == 401
    admin.auth = ("admin", "admin")
    report = admin.get("/manage/activity", params={"source": key["id"], "logs": True}).json()
    summary = report["activity"]["summary"]
    assert summary["requests"] == 2 and summary["tokens"] == 680 and summary["cached_tokens"] == 200
    assert summary["prefill_tps"] == 133.33 and summary["decode_tps"] == 20
    assert summary["average_seconds"] == 12 and len(report["logs"]) == 2
    assert report["logs"][0]["owner"] == key["id"] and "token" not in report["keys"][0]
    local = admin.get("/manage/activity", params={"source": "local", "kind": "image", "logs": True}).json()
    assert local["activity"]["summary"]["average_execution_seconds"] == 44
    assert local["activity"]["summary"]["average_queue_seconds"] == 6 and local["logs"][0]["model"] == "test-image"
    assert key["token"].encode() not in monitor.log_store.path.read_bytes()
    box.config.settings.request_logging = False
    assert admin.get("/manage/activity", params={"logs": True}).json()["logs"] == []


def test_statistics_and_log_retention_survive_restarts_independently(box, monkeypatch):
    from types import SimpleNamespace
    from box import monitoring

    now = 2_000_000_000
    monkeypatch.setattr(monitoring, "time", SimpleNamespace(time=lambda: now))
    config = box.config
    config.settings.statistics = config.settings.request_logging = True
    monitor = monitoring.Monitoring(config)
    monitor.record(CHAT, "test-text", 200, 1, kind="llm")
    assert not monitor.stats_store.path.exists() and not monitor.log_store.path.exists()
    empty = monitoring.Monitoring(config)
    assert empty.activity(24, "all", "", "")["summary"]["requests"] == 0
    assert empty.recent_logs(24, "all", "", "") == []

    previous = config.settings.model_copy()
    config.settings.statistics_retention_days = 7
    monitor.apply_retention(previous)
    reopened = monitoring.Monitoring(config)
    assert reopened.activity(24, "all", "", "")["summary"]["requests"] == 1
    assert reopened.recent_logs(24, "all", "", "") == []

    previous = config.settings.model_copy()
    config.settings.log_retention_days = 1
    monitor.apply_retention(previous)
    monitor.record(CHAT, "test-text", 200, 2, kind="llm")
    reopened = monitoring.Monitoring(config)
    assert reopened.activity(24, "all", "", "")["summary"]["requests"] == 2
    assert [row["seconds"] for row in reopened.recent_logs(24, "all", "", "")] == [2, 1]

    now += 2 * monitoring.DAY
    expired = monitoring.Monitoring(config)
    assert expired.activity(168, "all", "", "")["summary"]["requests"] == 2
    assert expired.recent_logs(168, "all", "", "") == []
    previous = config.settings.model_copy()
    config.settings.statistics_retention_days = 0
    expired.apply_retention(previous)
    assert not expired.stats_store.path.exists() and expired.log_store.path.exists()


def test_prisma_picker_and_scoped_webui_follow_selected_model(box, monkeypatch):
    from types import SimpleNamespace

    box.config.settings.prisma_playground = True
    box.config.settings.custom_model = "another-model"
    initial = box.config.profiles["test-text"].model_copy(update={"command": ["Engines/PrismML/llama-server.exe", "--ctx-size", "24576"]})
    box.config.profiles["test-text"] = initial
    box.config.profiles["another-model"] = initial.model_copy(update={"id": "another-model", "title": "Another"})
    run = []

    async def server(profile, mode):
        run.append(profile.id)
        return SimpleNamespace(url="http://127.0.0.1:1234")

    async def get(url, timeout):
        if url.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": run[-1]}]})
        assert url.endswith("/")
        return httpx.Response(200, text=(
            "<head></head><body><script>window.config={base: new URL('.', location).pathname.slice(0, -1)};"
            "</script></body>"
        ), headers={"Content-Type": "text/html"})

    monkeypatch.setattr(box.scheduler, "server", server)
    monkeypatch.setattr(box.api.client, "get", get)
    admin = TestClient(admin_app(box), client=("127.0.0.1", 34000), base_url="http://127.0.0.1")
    admin.auth = ("admin", "admin")
    selection = admin.get("/manage/prisma").json()
    assert selection["default"] == "another-model"
    assert {row["id"] for row in selection["models"] if row["id"] in box.config.profiles} == {"test-text", "another-model"}
    assert admin.get("/prisma/", follow_redirects=False).headers["location"] == "/prisma/another-model/"
    selected = admin.get("/prisma/test-text/")
    assert selected.status_code == 200 and '<base href="/prisma/test-text/">' in selected.text
    assert 'base: "/prisma/test-text"' in selected.text and 'nonce-' in selected.headers["Content-Security-Policy"]
    listed = admin.get("/prisma/test-text/v1/models")
    assert listed.json()["data"] == [{"id": "test-text"}]
    assert admin.get("/prisma/another-model/v1/models").json()["data"] == [{"id": "another-model"}]
    assert admin.post("/prisma/test-text/models/load", json={}, headers={"X-Inference-Box": "settings"}).status_code == 404
    assert admin.get("/prisma/test-embed/").status_code == 404
