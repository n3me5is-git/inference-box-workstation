import io
from types import SimpleNamespace

from playground import launcher


def test_bridge_accepts_only_the_playground_origin_and_api_routes(monkeypatch):
    seen = []

    class Response(io.BytesIO):
        code = 200
        headers = {"Content-Type": "application/json"}

    def upstream(request, **_kwargs):
        seen.append((request.method, request.full_url, request.get_header("Authorization"), request.data))
        return Response(b'{"data":[]}')

    monkeypatch.setattr(launcher.DIRECT, "open", upstream)
    handler = launcher.Handler.__new__(launcher.Handler)
    handler.headers = {
        "Host": "127.0.0.1:8783",
        "Origin": launcher.ORIGIN,
        "X-Playground-Target": "http://192.168.10.10:8780",
        "X-Playground-Method": "GET",
        "Authorization": "Bearer example",
    }
    handler.rfile = io.BytesIO()
    result = SimpleNamespace(status=None, data=None)

    def reply(status, data=b"", _mime=None):
        result.status, result.data = status, data

    handler.reply = reply
    handler.path = "/bridge/v1/catalog"
    handler.do_POST()
    assert (result.status, result.data) == (200, b'{"data":[]}')
    assert seen == [("GET", "http://192.168.10.10:8780/v1/catalog", "Bearer example", None)]

    handler.path = "/bridge/manage/settings"
    handler.do_POST()
    assert result.status == 405
    handler.path = "/bridge/v1/catalog"
    handler.headers["Origin"] = "https://unrelated.example"
    handler.do_POST()
    assert result.status == 403
    assert len(seen) == 1


def test_playground_request_status_bridge_is_read_only():
    from playground.launcher import FILES, allows

    status = "/v1/requests/" + "a" * 32
    assert allows(status, "GET")
    assert not allows(status, "POST")
    assert not allows(status, "DELETE")
    assert not allows("/v1/requests/bad", "GET")
    assert allows("/v1/native/models/zonos3-mini-gpu", "GET")
    assert not allows("/v1/native/models/zonos3-mini-gpu", "POST")
    assert not allows("/v1/native/models/../credentials", "GET")
    assert allows("/v1/native/inference", "POST")
    assert allows("/v1/audio/alignments", "POST")
    assert not allows("/v1/audio/alignments", "GET")
    assert not allows("/v1/native/inference", "GET")
    assert allows("/v1/audio/voices?model=zonos3-mini-gpu", "GET")
    assert not allows("/v1/audio/voices?model=zonos3-mini&path=anything", "GET")
    assert "/markdown-it.js" in FILES
    for path in ("/help.js", "/help.css"):
        assert (launcher.STATIC / FILES[path][0]).is_file()


def test_playground_audio_upload_preserves_length_without_buffering(monkeypatch):
    seen = []

    class Response(io.BytesIO):
        code = 200
        headers = {"Content-Type": "application/json"}

    def upstream(request, **_kwargs):
        seen.append((request.get_header("Content-length"), list(request.data)))
        return Response(b'{}')

    monkeypatch.setattr(launcher.DIRECT, "open", upstream)
    handler = launcher.Handler.__new__(launcher.Handler)
    handler.headers = {
        "X-Playground-Target": "http://192.168.10.10:8780",
        "Content-Length": "65537",
        "Content-Type": "multipart/form-data; boundary=example",
    }
    handler.rfile = io.BytesIO(b"a" * 65537)
    handler.reply = lambda status, _body, _mime: seen.append(status)
    handler.forward("POST", "/v1/audio/alignments")
    assert seen == [("65537", [b"a" * 65536, b"a"]), 200]
