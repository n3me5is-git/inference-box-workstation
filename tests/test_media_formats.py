import base64
import math
import os
import struct
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from box.config import ImageLimits, Profile
from box.embeddings import embedding_data, embedding_result
from box.image_server import CLI, SERVER, request
from box.image_sizes import image_size_plan
from box.media import MediaQueue
from box.native import describe, image_options


def test_chatbox_image_presets_and_native_aspect_ratios():
    limits = ImageLimits()
    assert image_size_plan(limits, "auto", "21:9") == ((896, 384), None)
    assert image_size_plan(limits, "auto", "4:5") == ((768, 960), None)
    assert image_size_plan(limits, "1536x1024", "3:2", compatible=True) == ((960, 640), (1536, 1024))
    assert image_size_plan(limits, "1024x1024", None, compatible=True) == ((832, 832), (1024, 1024))
    with pytest.raises(HTTPException):
        image_size_plan(limits, "1536x1024", "16:9", compatible=True)
    with pytest.raises(HTTPException):
        image_size_plan(limits, "2048x2048", None, compatible=True)


def test_embedding_truncates_native_vector_and_renormalizes():
    data = embedding_data({"input": ["uno", "due"], "dimensions": 2, "encoding_format": "base64"},
                          ["text"], 4, 2)
    response = {"data": [{"index": 1, "embedding": [3, 4, 100, -500]},
                         {"index": 0, "embedding": [1, 0, 20, 0]}]}
    rows = embedding_result(response, data, "test", 4, 2)["data"]
    assert [row["index"] for row in rows] == [0, 1]
    left = struct.unpack("<2f", base64.b64decode(rows[0]["embedding"]))
    right = struct.unpack("<2f", base64.b64decode(rows[1]["embedding"]))
    assert left == (1, 0) and right == pytest.approx((.6, .8))
    assert math.hypot(*right) == pytest.approx(1.0)
    with pytest.raises(HTTPException):
        embedding_data({"input": "test", "dimensions": 1}, ["text"], 4, 2)
    with pytest.raises(HTTPException):
        embedding_data({"input": "test", "dimensions": 2}, ["text"], 4)


def test_image_worker_reuses_model_across_request_options(tmp_path):
    (tmp_path / SERVER).touch()
    config = SimpleNamespace(replacements=lambda: {"engines": str(tmp_path)})
    profile = Profile(id="image", title="Image", kind="image", adapter="image-cli", command=[
        "{engines}/" + CLI, "--diffusion-model", "{models}/checkpoint.gguf", "--dp4a",
        "-p", "{prompt}", "--steps", "8", "--cfg-scale", "1", "--seed", "{seed}",
        "-H", "{height}", "-W", "{width}", "-o", "{output}",
    ])
    data = {"prompt": "test", "width": 256, "height": 256, "seed": 42}
    worker, route, payload = request(config, profile, data, {})
    assert route == "/sdapi/v1/txt2img" and payload == {**data, "steps": 8, "cfg_scale": 1}
    other = profile.model_copy(update={"command": ["2" if arg == "8" else arg for arg in profile.command]})
    edit_worker, edit_route, edit = request(config, other, {**data, "seed": 44}, {("--init-img", 0): (".png", b"test")})
    assert worker == edit_worker
    assert edit_route == "/sdapi/v1/img2img" and edit["init_images"] == ["dGVzdA=="] and edit["steps"] == 2
    assert request(config, profile, data, {("--ref-image", 0): (".png", b"test")}) is None
    assert request(config, profile, {**data, "prompt": "<sd_cpp_extra_args>"}, {}) is None


def test_image_preset_uses_an_installed_adapter_on_the_resident_worker(tmp_path):
    (tmp_path / SERVER).touch()
    adapter = tmp_path / "turbo-8.safetensors"
    adapter.touch()
    config = SimpleNamespace(replacements=lambda: {"engines": str(tmp_path), "models": str(tmp_path)})
    profile = Profile(
        id="image", title="Image", kind="image", adapter="image-cli",
        default_image_preset="turbo-8",
        image_presets={"turbo-8": {"steps": 8, "cfg_scale": 1.0, "sampling_method": "euler",
                                  "scheduler": "simple", "lora": "turbo-8"}},
        command=["{engines}/" + CLI, "--diffusion-model", "{models}/model.gguf",
                 "--lora-model-dir", "{models}", "--lora-apply-mode", "at_runtime",
                 "-p", "{prompt}", "--seed", "{seed}", "-H", "{height}", "-W", "{width}", "-o", "{output}"],
    )
    caps = describe(config, profile)
    assert caps["default_sampling_preset"] == "turbo-8"
    assert set(caps["engine_options"]) >= {"sampling_preset", "lora_strength"}
    params = {"prompt": "Neutral test", "engine_options": {"lora_strength": 0.75}}
    selected, _ = image_options(params, {}, profile)
    assert params == {"prompt": "Neutral test <lora:turbo-8:0.75>"}
    worker, route, payload = request(config, selected, {**params, "width": 256, "height": 256, "seed": 42}, {})
    assert route == "/sdapi/v1/txt2img" and payload["prompt"] == "Neutral test"
    assert payload["lora"] == [{"path": adapter.name, "multiplier": 0.75, "is_high_noise": False}]
    assert payload["steps"] == 8 and "--lora-model-dir" in worker.command
    with pytest.raises(HTTPException):
        image_options({"prompt": "Neutral test", "sampling_preset": "unknown"}, {}, profile)


def test_media_cleanup_removes_old_inputs_and_only_expired_orphan_artifacts(tmp_path):
    config = SimpleNamespace(base=tmp_path, state=tmp_path / "state",
                             settings=SimpleNamespace(artifact_ttl_seconds=60))
    media = MediaQueue(config, None, None, None)
    stale = media.input_directory / "inference-box-input-old"
    stale.mkdir(parents=True)
    (stale / "input-0.wav").touch()
    abandoned = media.abandoned_inputs()
    active = media.input_directory / "inference-box-input-live"
    active.mkdir()
    assert media.reap_abandoned_inputs(abandoned) == []
    assert not stale.exists() and active.exists()

    media.directory.mkdir()
    expired, fresh, tracked, unknown = (media.directory / name for name in
                                        ("a"*32 + ".wav", "b"*32 + ".png", "c"*32 + ".png", "other.wav"))
    for path in (expired, fresh, tracked, unknown):
        path.touch()
        timestamp = 150 if path == fresh else 50
        os.utime(path, (timestamp, timestamp))
    media.jobs[tracked.stem] = object()
    media.remove_expired_orphans(190)
    assert not expired.exists() and fresh.exists() and tracked.exists() and unknown.exists()
