
import asyncio
import base64
import io
import json
import wave
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse

from box import native
from box.api import CHAT
from box.config import Configuration
from box.security import Principal
from box.service import Runtime


@pytest.fixture
def local(tmp_path):
    return Runtime(Configuration(tmp_path, tmp_path, None))


@pytest.fixture
def clip():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        file.writeframes(b"\0" * 640)
    return base64.b64encode(buffer.getvalue()).decode()


def test_zonos_default_voice_and_reference_use_separate_sources(local, clip):
    config = local.config
    profile = config.profiles["zonos3-mini"]
    spec = Path(native.audio_profile(profile).engine_config["models"][0]["model_spec_override"]
                .format_map(config.replacements()))
    spec.parent.mkdir(parents=True)
    spec.write_text(json.dumps({"languages": ["it"], "options": {"request": [
        {"name": "speaking_rate_bps", "type": "float"}, {"name": "speaker_embedding_file", "type": "path"},
    ]}}), encoding="utf-8")
    prepared, _, data, _, _ = native.prepare_speech(
        config, profile, {"input": "ciao", "voice": "ginevra", "language": "it",
                          "options": {"speaking_rate_bps": 12}}, {}, "speech")
    entry = prepared.engine_config["models"][0]
    assert entry["default_voice_preset"] == "ginevra"
    assert "speaker_embedding_file" not in entry["default_request_options"]
    assert entry["session_options"]["voice_cache_slots"] == 0
    assert data["voice"] == "ginevra" and data["options"] == {"language": "it", "speaking_rate_bps": 12}
    _, _, data, _, files = native.prepare_speech(
        config, profile, {"input": "ciao", "language": "it"}, {"reference_audio": clip}, "speech")
    assert data["voice_ref"] == {"type": "base64", "data": clip} and not files and "voice" not in data
    with pytest.raises(HTTPException):
        native.prepare_speech(config, profile, {"input": "ciao", "voice_ref": {"type": "path", "path": "C:/sample.wav"}},
                              {}, "speech")
    with pytest.raises(HTTPException):
        native.prepare_speech(config, profile, {"input": "ciao", "options": {"speaker_embedding_file": "sample.npy"}},
                              {}, "speech")
    _, route, encoding, _, _ = native.prepare_speech(config, profile, {}, {"reference_audio": clip}, "encode_reference")
    assert route == "/v1/tasks/run" and encoding["request"]["options"]["encode_reference_only"] is True


def test_vox_stream_keeps_style_transcript_and_clone(local, clip):
    config = local.config
    prepared, route, data, stream, _ = native.prepare_speech(config, config.profiles["voxcpm2"], {
        "prompt": "Ciao!", "tone": "warm", "reference_text": "Campione", "stream_format": "audio",
    }, {"reference_audio": clip}, "speech")
    assert stream == "audio" and route == "/v1/audio/speech"
    assert data["input"] == "(warm) Ciao!" and data["reference_text"] == "Campione"
    assert data["response_format"] == "pcm" and data["options"]["retry_badcase"] is False
    assert prepared.engine_config["models"][0]["mode"] == "streaming"


def test_native_stt_validates_fields_and_preserves_repetition(local, clip, monkeypatch):
    api = local.api
    monkeypatch.setattr(local.config, "available", lambda _: True)
    monkeypatch.setattr(api, "relay", AsyncMock(return_value=Response("ok")))
    principal = Principal("limited", ("parakeet-v3-cpu",), (native.NATIVE,), "exact")
    body = {"model": "parakeet-v3-cpu", "attachments": {"audio": clip}, "parameters": {
        "automatic_punctuation": False, "timestamp_granularities": ["word", "segment"],
        "speech_contexts": [{"phrases": ["Torino"], "boost": 5}],
    }}
    asyncio.run(api.native_inference(body, principal))
    args, kwargs = api.relay.await_args
    assert args[1] == "cpu"
    files, fields = kwargs["multipart"]
    assert files["file"][1].startswith(b"RIFF")
    assert ("automatic_punctuation", "false") in fields
    assert [value for key, value in fields if key == "timestamp_granularities[]"] == ["word", "segment"]
    assert json.loads(dict(fields)["speech_contexts"])[0]["phrases"] == ["Torino"]
    with pytest.raises(HTTPException) as error:
        asyncio.run(api.native_inference({**body, "model": "parakeet-v3-gpu"}, principal))
    assert error.value.status_code == 403


def test_whisperx_character_alignment_is_discoverable_and_forwarded(local, clip, monkeypatch):
    api = local.api
    principal = Principal("local")
    monkeypatch.setattr(local.config, "available", lambda _: True)
    monkeypatch.setattr(api, "relay", AsyncMock(return_value=Response("ok")))
    body = {"model": "whisperx-large-v3-gpu", "attachments": {"audio": clip}, "parameters": {
        "language": "it", "response_format": "verbose_json", "timestamp_granularities": ["char", "word"],
    }}
    asyncio.run(api.native_inference(body, principal))
    args, call = api.relay.await_args
    assert args[1] == "gpu"
    assert [value for key, value in call["multipart"][1] if key == "timestamp_granularities[]"] == ["char", "word"]
    profile, _ = local.config.resolve(body["model"])
    assert native.describe(local.config, profile)["alignment_languages"] == ["it", "en"]
    assert native.REALTIME not in next(model for model in api.catalog(principal) if model["id"] == body["model"])["endpoints"]


def test_parakeet_character_alignment_keeps_transcript_and_diarization(local, clip, monkeypatch):
    api = local.api
    principal = Principal("limited", ("parakeet-v3-cpu",), (native.NATIVE,), "exact")
    word = {"word": "Ciao!", "start": .01, "end": .1, "speaker": "speaker_0"}
    char = {"char": "C", "start": .01, "end": .02}
    monkeypatch.setattr(local.config, "available", lambda _: True)
    monkeypatch.setattr(api, "relay", AsyncMock(side_effect=[
        JSONResponse({"text": "Ciao!", "language": "it", "words": [word]}),
        JSONResponse({"characters": [char], "language": "it"}),
    ]))
    payload = {"model": "parakeet-v3-cpu", "attachments": {"audio": clip}, "parameters": {
        "language": "it", "diarization": True, "timestamp_granularities": ["char", "segment"],
    }}
    response = json.loads(asyncio.run(api.native_inference(payload, principal)).body)
    assert response["text"] == "Ciao!" and response["words"] == [word] and response["characters"] == [char]
    assert response["alignment"]["method"] == "wav2vec2-ctc" and len(response["segments"]) == 1
    first, second = api.relay.await_args_list
    assert ("timestamp_granularities[]", "char") not in first.kwargs["multipart"][1]
    assert ("diarization", "true") in first.kwargs["multipart"][1]
    assert second.args[0].command[-1] == "--alignment-only"
    assert not any(path.endswith("/model.bin") for path in second.args[0].assets)
    assert second.args[1:3] == ("cpu", "/align") and second.kwargs["allow_disabled"]


def test_raw_ocr_forwards_prism_options_without_accepting_remote_assets(local, monkeypatch):
    api = local.api
    monkeypatch.setattr(local.config, "available", lambda _: True)
    monkeypatch.setattr(api, "relay", AsyncMock(return_value=Response("ok")))
    body = {"model": "minicpm-ocr", "parameters": {
        "messages": [{"role": "user", "content": "Trascrivi"}], "typical_p": .9, "grammar": "root ::= 'ok'",
    }}
    asyncio.run(api.native_inference(body, Principal("local")))
    args, call = api.relay.await_args
    assert args[2] == CHAT and call["data"]["typical_p"] == .9 and "grammar" in call["data"]
    body["parameters"]["messages"][0]["content"] = [
        {"type": "image_url", "image_url": {"url": "https://example.com/image.jpg"}}]
    with pytest.raises(HTTPException):
        asyncio.run(api.native_inference(body, Principal("local")))


def test_native_image_job_keeps_exact_owner_and_removes_uploaded_file(local, monkeypatch):
    monkeypatch.setattr(local.config, "available", lambda _: True)
    tracks = []
    principal = Principal("owner", ("flux2-klein",), (native.NATIVE,), "exact")

    async def render(profile, mode, target, **_):
        assert profile.command.count("--steps") == 1
        assert profile.command[profile.command.index("--steps") + 1] == "3"
        source = Path(profile.command[profile.command.index("--ref-image") + 1])
        assert source.is_file()
        tracks.append(source)
        target.write_bytes(b"PNG")

    monkeypatch.setattr(local.scheduler, "run_file", render)

    async def run():
        raw = base64.b64encode(b"\x89PNG\r\n\x1a\nmore").decode()
        reply = await local.api.native_inference({"model": "flux2-klein", "parameters": {
            "prompt": "A cup", "width": 512, "height": 512, "steps": 3,
        }, "attachments": {"reference_images": [raw]}}, principal)
        job = local.media.owned(json.loads(reply.body)["id"], principal)
        await job.task
        assert job.status == "completed" and tracks and not tracks[0].exists()
        with pytest.raises(HTTPException):
            local.media.owned(job.id, Principal("other"))
    asyncio.run(run())


def test_music_engine_options_and_uploads_are_profile_specific(clip):
    options, files = native.music_options({"engine_options": {"sampler": "euler", "guidance_scale": 2}},
        "stable-audio-3", {"source_audio": clip}, 1024)
    assert options["engine_options"]["guidance_scale"] == 2 and files["source_audio"][1].startswith(b"RIFF")
    with pytest.raises(HTTPException):
        native.music_options({"engine_options": {"dump_latent": "bad"}}, "stable-audio-3", {}, 1024)
    with pytest.raises(HTTPException):
        native.music_options({"engine_options": {"lm_adapter": "path"}}, "minimax-music-3", {}, 1024)
