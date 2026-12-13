import base64
import binascii
import copy
import json
import math
import re
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException
from PIL import Image, ImageOps

from .config import ImageLimits, read_json
from .embeddings import dimension_capabilities
from .image_sizes import COMMON_RATIOS, COMPATIBLE_PRESETS, format_size, largest_native

NATIVE = "/v1/native/inference"
REALTIME = "/v1/audio/transcriptions/realtime"
DIARIZE = "/v1/audio/diarizations"
ALIGN = "/v1/audio/alignments"

ASR_FIELDS = {
    "language", "response_format", "automatic_punctuation", "verbatim", "profanity_filter",
    "timestamp_granularities[]", "diarization", "max_speaker_count", "speech_contexts", "prompt", "streaming",
}
WHISPERX_FIELDS = {"language", "response_format", "timestamp_granularities[]", "beam_size", "vad_filter", "prompt",
                   "initial_prompt", "hotwords", "condition_on_previous_text", "temperature", "task"}
IMAGE_FLAGS = set("""
steps cfg-scale img-cfg-scale negative-prompt sampling-method scheduler sigmas guidance slg-scale skip-layers
skip-layer-start skip-layer-end eta flow-shift strength clip-skip timestep-shift rng sampler-rng prediction
extra-sample-args ref-image-args image-preprocess cache-mode cache-option scm-mask scm-policy vae-tile-size
vae-relative-tile-size vae-tile-overlap circular circularx circulary increase-ref-index disable-image-metadata
""".split())
IMAGE_SWITCHES = {"circular", "circularx", "circulary", "increase-ref-index", "disable-image-metadata"}
IMAGE_FILES = {"init_image": "--init-img", "mask": "--mask", "reference_images": "--ref-image"}
IMAGE_EDIT_MODES = {"init_image": "img2img", "mask": "mask", "reference_images": "reference"}
MAX_IMAGE_BYTES = 8 * 2**20
VOICE_FILES = {"speaker_embedding": "speaker_embedding_file", "reference_codes": "reference_codes_file",
               "cfm_noise": "cfm_noise_file"}
AUDIO_TOP = {
    "input", "voice", "voice_ref", "reference_text", "language", "response_format", "stream_format", "speed",
    "speaking_rate", "seed", "temperature", "top_k", "top_p", "max_tokens", "max_steps", "repetition_penalty",
    "guidance_scale", "num_inference_steps", "instruct", "instructions", "options", "tone", "busy_timeout_ms",
}
MUSIC_FIELDS = {
    "ace-step-1.5": {
        "engine_options": set("negative_prompt bpm keyscale timesignature vocal_language".split()),
        "plan_options": set("""
        lm_temperature lm_cfg_scale lm_cfg_cutoff_ratio lm_top_p lm_min_p lm_cfg_min_p lm_cfg_logprob lm_cfg_rescale
        lm_top_k lm_rep_penalty lm_rep_window lm_rep_mode lm_dry_base lm_dry_min_len lm_negative_prompt lm_seed
        use_cot_caption lm_mode
        """.split()),
        "synth_options": set("""
        inference_steps guidance_scale shift custom_timesteps dit_sliding_window audio_cover_strength cover_noise_strength
        cover_noise_method repainting_start repainting_end task_type track latent_shift latent_rescale lss_strength
        lss_var_thresh lss_dc_remove peak_clip get_lrc evict_lm vae_chunk batch_cfg
        """.split()),
    },
    "stable-audio-3": {"engine_options": set("""
        steps sampler guidance_scale seed_b seed_blend strength rms_match env_match mix band_blend band_freq
        band_width out_sr
        """.split())},
    "minimax-music-3": {"engine_options": set("""
        max_frames min_frames ar_seed steps cfg_flow flow_uncond_interval flow_hop_frames get_wav_bits get_lrc
        depth_fused flow_shift apg_norm_threshold lm_temperature lm_top_k lm_top_p lm_rep_penalty lm_rep_window
        lm_rep_mode lm_dry_base lm_dry_min_len lm_kv_q8 require_eos stop_after_first_eos eos_rounds eos_handoff
        handoff_seed forced_semantic forced_acoustic lm_force_bias a2a_strength a2a_hold a2a_source_seconds
        """.split())},
}
MUSIC_FILES = {"ace-step-1.5": {"source_audio", "reference_audio"},
               "stable-audio-3": {"source_audio"}, "minimax-music-3": {"source_audio"}}


def object_value(value, name):
    if not isinstance(value, dict):
        raise HTTPException(400, f"{name} must be an object")
    return value.copy()


def scalar(value):
    return type(value) in {str, int, bool} and (not isinstance(value, str) or "\x00" not in value) or (
        type(value) is float and math.isfinite(value)
    )


def inline_bytes(value, kind, limit):
    if not isinstance(value, str):
        raise HTTPException(400, f"{kind} requires base64 data")
    if value.startswith("data:"):
        header, _, value = value.partition(",")
        if not header.lower().endswith(";base64"):
            raise HTTPException(400, f"Invalid {kind} data URL")
    if len(value) > (limit + 2) // 3 * 4:
        raise HTTPException(413, f"{kind} exceeds {limit} bytes")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(400, f"Invalid {kind} base64") from exc
    if not data or len(data) > limit:
        raise HTTPException(400, f"Invalid {kind} size")
    return data


def wav_bytes(value, limit):
    data = inline_bytes(value, "WAV", limit)
    if data[:4] not in {b"RIFF", b"RF64"} or data[8:12] != b"WAVE":
        raise HTTPException(400, "A WAV file is required")
    return data


def stt_attachment(profile, value, limit):
    if profile.adapter != "whisperx":
        return "sample.wav", wav_bytes(value, limit), "audio/wav"
    data = inline_bytes(value, "Audio", limit)
    if data.startswith((b"RIFF", b"RF64")) and data[8:12] == b"WAVE":
        return "sample.wav", data, "audio/wav"
    if data.startswith(b"fLaC"):
        return "sample.flac", data, "audio/flac"
    if data.startswith(b"OggS"):
        return "sample.ogg", data, "audio/ogg"
    if data.startswith(b"ID3") or (len(data) > 2 and data[0] == 255 and data[1] & 224 == 224):
        return "sample.mp3", data, "audio/mpeg"
    raise HTTPException(415, "Attach WAV, MP3, FLAC or Ogg audio")


def audio_spec(config, profile):
    for entry in (profile.engine_config or {}).get("models", []):
        if entry.get("id") != profile.upstream_model:
            continue
        if spec := entry.get("model_spec_override"):
            try:
                return read_json(Path(spec.format_map(config.replacements())), {})
            except (OSError, ValueError, KeyError):
                return {}
    return {}


def audio_profile(profile, stream=False):
    if profile.kind != "tts" or profile.id not in {"zonos3-mini", "voxcpm2"}:
        return profile
    if not profile.engine_config:
        return profile
    engine = copy.deepcopy(profile.engine_config)
    for entry in engine["models"]:
        if entry.get("id") != profile.upstream_model:
            continue
        defaults = entry.setdefault("default_request_options", {})
        session = entry.setdefault("session_options", {})
        if profile.id == "zonos3-mini":
            session["voice_cache_slots"] = 0
            if embedding := defaults.pop("speaker_embedding_file", None):
                entry.setdefault("voice_presets", {}).setdefault("ginevra", {"options": {"speaker_embedding_file": embedding}})
                entry.setdefault("default_voice_preset", "ginevra")
            defaults.setdefault("language", "it")
        else:
            session["prompt_cache_slots"] = 0
        if stream:
            entry["mode"] = "streaming"
    return profile.model_copy(update={"engine_config": engine})


def voice_profiles(profile):
    normalized = audio_profile(profile)
    for entry in (normalized.engine_config or {}).get("models", []):
        if entry.get("id") == profile.upstream_model:
            preset = entry.get("default_voice_preset")
            return sorted(entry.get("voice_presets", {})), preset if isinstance(preset, str) else None
    return [], None


def prepare_speech(config, profile, params, attachments, operation):
    from .media import text_input

    for alias in ("text", "prompt"):
        if alias in params:
            if "input" in params:
                raise HTTPException(400, "Provide one input text")
            params["input"] = params.pop(alias)
    options = object_value(params.pop("options", {}), "options")
    spec = audio_spec(config, profile)
    schema = {field["name"]: field for field in spec.get("options", {}).get("request", [])}
    for key, value in options.items():
        field = schema.get(key)
        if not field or field.get("type") == "path" or not scalar(value):
            raise HTTPException(400, f"Unsupported voice option {key}. See model capabilities for accepted options.")
    if set(params) - AUDIO_TOP:
        raise HTTPException(400, "Unsupported speech field. Use the model's options object.")
    if "speaker_mode" in options and options["speaker_mode"] == "reference":
        root = config.root / "Models/TTS/zonos3-mini"
        if profile.id != "zonos3-mini" or not all((root / file).is_file()
                for file in ("zac-encoder.gguf", "ssl-teacher.gguf")):
            raise HTTPException(400, "Zonos ZAC reference mode requires the optional ZAC encoder and SSL teacher weights")
    if "encode_reference_only" in options and operation != "encode_reference":
        raise HTTPException(400, "Use the encode_reference operation to return the reference embedding")
    voice = params.get("voice")
    if voice in ("", "default", None):
        params.pop("voice", None)
        voice = None
    else:
        presets, _ = voice_profiles(profile)
        if not isinstance(voice, str) or voice not in presets:
            raise HTTPException(400, "Unknown voice. Select a configured voice or upload a reference WAV.")
    if set(attachments) - ({"reference_audio"} | VOICE_FILES.keys()):
        raise HTTPException(400, "Unknown speech attachment")
    ref = attachments.get("reference_audio")
    if "voice_ref" in params:
        entry = params.pop("voice_ref")
        if ref is not None or not isinstance(entry, dict) or set(entry) != {"type", "data"} or entry["type"] != "base64":
            raise HTTPException(400, "Use one inline base64 WAV reference")
        ref = entry["data"]
    files = {}
    locations = {"zonos3-mini": {"speaker_embedding", "reference_codes"}, "voxcpm2": {"cfm_noise"}}
    for name in set(attachments) - {"reference_audio"}:
        if name not in locations.get(profile.id, ()):
            raise HTTPException(400, f"{name} is unavailable for this model")
        content = inline_bytes(attachments[name], name, 5 * 2**20)
        if name != "cfm_noise" and not content.startswith(b"\x93NUMPY"):
            raise HTTPException(400, "A NumPy .npy upload is required")
        files[VOICE_FILES[name]] = (".npy", content)
    conditions = sum((voice is not None, ref is not None, "speaker_embedding_file" in files, "reference_codes_file" in files))
    if conditions > 1:
        raise HTTPException(400, "Choose one voice source")
    if ref is not None:
        raw = wav_bytes(ref, 5 * 2**20)
        params["voice_ref"] = {"type": "base64", "data": base64.b64encode(raw).decode("ascii")}
    if "tone" in params:
        if profile.id != "voxcpm2":
            raise HTTPException(400, "Use Zonos acoustic controls or choose VoxCPM2 for text voice design")
        tone = text_input(params, "tone", 300)
        params.pop("tone")
        params["input"] = f"({tone}) " + text_input(params, "input", 2200)
    if ("instruct" in params or "instructions" in params) and profile.id in {"zonos3-mini", "voxcpm2"}:
        raise HTTPException(400, "Use tone for VoxCPM2 or acoustic options for Zonos")
    if params.get("speed", params.get("speaking_rate", 1)) != 1 and profile.id in {"zonos3-mini", "voxcpm2"}:
        raise HTTPException(400, "Use Zonos speaking_rate_bps or a VoxCPM2 style description")
    if "reference_text" in params and profile.id == "zonos3-mini":
        raise HTTPException(400, "Zonos conditions the voice on audio or an embedding, without a reference transcript")
    if "language" in params and profile.id == "zonos3-mini":
        lang = text_input(params, "language", 24)
        options.setdefault("language", lang)
    params.setdefault("response_format", "pcm" if params.get("stream_format") else "wav")
    stream_mode = params.get("stream_format")
    if stream_mode not in (None, "sse", "audio"):
        raise HTTPException(400, "stream_format must be sse or audio")
    if params["response_format"] not in ("wav", "json", "b64_json", "pcm", "mp3"):
        raise HTTPException(400, "Unsupported speech response format")
    if (params["response_format"] == "pcm") != bool(stream_mode):
        raise HTTPException(400, "PCM requires stream_format and speech streaming uses PCM")
    backend = audio_profile(profile, bool(stream_mode))
    if conditions and files.keys() & {"speaker_embedding_file", "reference_codes_file"}:
        engine = copy.deepcopy(backend.engine_config)
        for entry in engine["models"]:
            if entry.get("id") == profile.upstream_model:
                entry.pop("default_voice_preset", None)
        backend = backend.model_copy(update={"engine_config": engine})
    if stream_mode and profile.id == "voxcpm2":
        options.setdefault("retry_badcase", False)
    backend_id = profile.upstream_model or profile.id
    if operation == "encode_reference":
        if profile.id != "zonos3-mini" or "voice_ref" not in params or stream_mode:
            raise HTTPException(400, "Reference encoding requires Zonos and a WAV upload")
        return backend, "/v1/tasks/run", {"model": backend_id, "request": {
            "text": params.get("input") or ".", "voice_ref": params["voice_ref"],
            "options": {**options, "encode_reference_only": True}
        }}, None, files
    text_input(params, "input", 2500)
    return backend, "/v1/audio/speech", {**params, "model": backend_id, "options": options}, stream_mode, files


def temporary_input_directory(root):
    root.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix="inference-box-input-", dir=root)


@contextmanager
def temporary_files(files, root):
    if not files:
        yield {}
        return
    with temporary_input_directory(root) as directory:
        result = {}
        for index, (key, (ext, binary)) in enumerate(files.items()):
            path = Path(directory) / f"input-{index}{ext}"
            path.write_bytes(binary)
            result[key] = str(path)
        yield result


def alignment_worker(config):
    profile = config.profiles.get("whisperx-large-v3")
    if not profile or profile.adapter != "whisperx":
        return None
    backend = profile.model_copy(update={
        "id": "stt-character-aligner",
        "command": [*profile.command, "--alignment-only"],
        "assets": [asset for asset in profile.assets if not asset.endswith("/model.bin")],
    })
    return backend if config.available(backend) else None


def parakeet_alignment_segments(payload):
    if segments := payload.get("segments"):
        return [{key: row[key] for key in ("text", "start", "end")} for row in segments
                if row.get("text", "").strip() and row.get("end", 0) > row.get("start", 0)]
    segments = []
    speaker = None
    for row in payload.get("words", []):
        word = row.get("word") or row.get("text")
        start, end = row.get("start"), row.get("end")
        if not word or not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= start:
            continue
        current_speaker = row.get("speaker")
        if not segments or end - segments[-1]["start"] > 15 or current_speaker != speaker:
            segments.append({"text": word.strip(), "start": start, "end": end})
        else:
            segments[-1]["text"] += " " + word.strip()
            segments[-1]["end"] = end
        speaker = current_speaker
    return segments


def stt_fields(params, *, diarize=False, strict=True, profile=None):
    whisperx = profile is not None and profile.adapter == "whisperx"
    accepted = {"mode"} if diarize else (WHISPERX_FIELDS if whisperx else ASR_FIELDS) | {"timestamp_granularities"}
    if strict and set(params) - accepted:
        raise HTTPException(400, f"Unsupported transcription fields: {', '.join(sorted(set(params) - accepted))}")
    fields = []
    for key, value in params.items():
        if key not in accepted:
            continue
        if key in {"timestamp_granularities", "timestamp_granularities[]"}:
            values = value if isinstance(value, list) else [value]
            choices = ("word", "segment", "char") if whisperx or (
                profile is not None and profile.id == "parakeet-v3") else ("word", "segment")
            if any(item not in choices for item in values):
                raise HTTPException(400, "Supported timestamp granularities: " + ", ".join(choices))
            fields.extend(("timestamp_granularities[]", item) for item in values)
        elif key == "speech_contexts" and isinstance(value, list):
            fields.append((key, json.dumps(value, ensure_ascii=False)))
        elif scalar(value):
            fields.append((key, str(value).lower() if type(value) is bool else str(value)))
        else:
            raise HTTPException(400, f"Invalid NeMo field {key}")
    return fields


def align_fields(params):
    if set(params) - {"language", "text", "segments"}:
        raise HTTPException(400, "Provide language and text or timed segments")
    language = params.get("language")
    if language not in {"it", "en"}:
        raise HTTPException(422, "Choose Italian (it) or English (en)")
    text, segments = params.get("text"), params.get("segments")
    if isinstance(text, str) and text.strip() and segments is None:
        return [("language", language), ("text", text)]
    if isinstance(segments, list) and segments and text is None:
        return [("language", language), ("segments_json", json.dumps(segments, ensure_ascii=False))]
    raise HTTPException(400, "Provide either a reference transcript or timed segments")


def image_limits(profile):
    if profile.image_limits is not None:
        return profile.image_limits
    return ImageLimits(edit_modes=["img2img", "mask", "reference"] if profile.id == "flux2-klein"
                       else ["img2img", "mask"])


def image_capabilities(profile):
    limits = image_limits(profile)
    preferred = [limits.default_size, (512, 512), (768, 512), (768, 768), (768, 1024),
                 (1024, 768), (576, 1024), (1024, 576)]
    sizes = {f"{width}x{height}": (width, height) for width, height in preferred if limits.accepts(width, height)}
    ratios = {ratio: format_size(pair) for ratio in COMMON_RATIOS if
              (pair := largest_native(limits, *map(int, ratio.split(":")))) is not None}
    sizes.update((value, None) for value in ratios.values())
    compatibility = {format_size(size): format_size(native) for size in COMPATIBLE_PRESETS
                     if (native := largest_native(limits, *size)) and native[0] < size[0] and not limits.accepts(*size)}
    return {"default_size": "x".join(map(str, limits.default_size)), "supported_sizes": list(sizes),
            "aspect_ratios": list(ratios), "sizes_by_aspect_ratio": ratios,
            "compatible_output_sizes": compatibility, "min_dimension": limits.min_dimension, "max_dimension": limits.max_dimension,
            "max_pixels": limits.max_pixels, "dimension_step": limits.dimension_step,
            "edit_modes": limits.edit_modes, "max_reference_images": 4 if "reference" in limits.edit_modes else 0,
            "max_input_images": 4 if "reference" in limits.edit_modes else int("img2img" in limits.edit_modes),
            "input_formats": ["image/png", "image/jpeg"], "output_format": "image/png",
            "max_image_bytes": MAX_IMAGE_BYTES, "max_images_per_request": 1,
            **({"default_sampling_preset": profile.default_image_preset,
                "sampling_presets": {name: preset.model_dump(exclude_none=True)
                                     for name, preset in profile.image_presets.items()}}
               if profile.image_presets else {})}


def edit_attachments(profile, images, mask):
    modes = image_limits(profile).edit_modes
    if mask is not None:
        if "mask" not in modes or len(images) != 1:
            raise HTTPException(400, "A mask requires one source image and a mask-compatible model")
        try:
            with Image.open(BytesIO(images[0])) as source, Image.open(BytesIO(mask)) as stencil:
                if (stencil.format != "PNG" or source.size != stencil.size
                        or source.width * source.height > 4096**2):
                    raise HTTPException(400, "The PNG mask must match the source image dimensions")
                if "A" in stencil.getbands() or "transparency" in stencil.info:
                    stencil = ImageOps.invert(stencil.convert("RGBA").getchannel("A"))
                    with BytesIO() as data:
                        stencil.save(data, format="PNG")
                        mask = data.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise HTTPException(400, "Invalid source image or mask") from exc
        return {"init_image": images[0], "mask": mask}
    if "reference" in modes:
        return {"reference_images": images}
    if len(images) != 1 or "img2img" not in modes:
        raise HTTPException(400, "This model needs one source image and supports no reference array")
    return {"init_image": images[0]}


def image_options(params, attachments, profile):
    extra = object_value(params.pop("engine_options", {}), "engine_options")
    if "width" in params or "height" in params:
        width, height = params.pop("width", None), params.pop("height", None)
        if "size" in params or type(width) is not int or type(height) is not int:
            raise HTTPException(400, "Use size or provide both integer dimensions")
        params["size"] = f"{width}x{height}"
    normal = {"prompt", "size", "aspect_ratio", "seed", "n", "response_format"}
    for key in set(params) - normal:
        value = params.pop(key)
        extra.setdefault(key, value)
    selected = extra.pop("sampling_preset", profile.default_image_preset)
    strength = extra.pop("lora_strength", None)
    if selected is not None:
        if not isinstance(selected, str) or selected not in profile.image_presets:
            raise HTTPException(400, "Choose one of the model's sampling_presets")
        preset = profile.image_presets[selected]
        for key in ("steps", "cfg_scale", "sampling_method", "scheduler", "negative_prompt"):
            if (value := getattr(preset, key)) is not None and key not in extra and key.replace("_", "-") not in extra:
                extra[key] = value
        if preset.lora:
            strength = 1.0 if strength is None else strength
            if type(strength) not in (int, float) or not 0 <= strength <= 2:
                raise HTTPException(400, "lora_strength must be between 0 and 2")
            if isinstance(params.get("prompt"), str) and strength:
                params["prompt"] += f" <lora:{preset.lora}:{strength:g}>"
            strength = None
    if strength is not None:
        raise HTTPException(400, "lora_strength requires a sampling preset with a LoRA")
    overrides = {}
    for key, value in extra.items():
        flag = key.removeprefix("--").replace("_", "-")
        repeated = flag == "image-preprocess" and isinstance(value, list) and 1 <= len(value) <= 8
        values = value if repeated else [value]
        if (flag not in IMAGE_FLAGS or not all(scalar(item) for item in values) or flag in overrides):
            raise HTTPException(400, f"Unsupported image option {key}")
        if flag in IMAGE_SWITCHES and type(value) is not bool:
            raise HTTPException(400, f"{key} must be a boolean")
        if flag == "steps" and (type(value) is not int or not 1 <= value <= 150):
            raise HTTPException(400, "steps must be between 1 and 150")
        if any(isinstance(item, str) and len(item) > 4000 for item in values):
            raise HTTPException(400, f"{key} is too long")
        overrides[flag] = value
    for prompt in (params.get("prompt"), overrides.get("negative-prompt")):
        if isinstance(prompt, str):
            for name in re.findall(r"<lora:([^:>]+)", prompt, flags=re.IGNORECASE):
                if not re.fullmatch(r"[a-zA-Z0-9_ .-]{1,100}", name) or ".." in name:
                    raise HTTPException(400, "LoRA names must refer to an installed name, without a path")
    if set(attachments) - IMAGE_FILES.keys():
        raise HTTPException(400, "Unknown image attachment")
    enabled = image_limits(profile).edit_modes
    if any(IMAGE_EDIT_MODES[key] not in enabled for key in attachments):
        raise HTTPException(400, "This model does not support one of the requested image edit modes")
    files = {}
    for key, value in attachments.items():
        values = value if key == "reference_images" and isinstance(value, list) else [value]
        if len(values) > 4:
            raise HTTPException(400, "Use at most four reference images")
        for index, item in enumerate(values):
            raw = item if isinstance(item, bytes) else inline_bytes(item, "image", MAX_IMAGE_BYTES)
            if len(raw) > MAX_IMAGE_BYTES:
                raise HTTPException(413, "Image exceeds 8 MiB")
            ext = ".png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg" if raw.startswith(b"\xff\xd8\xff") else None
            if not ext:
                raise HTTPException(400, "Use PNG or JPEG image uploads")
            files[(IMAGE_FILES[key], index)] = (ext, raw)
    if "mask" in attachments and "init_image" not in attachments:
        raise HTTPException(400, "An image mask requires init_image")
    command = []
    i = 0
    while i < len(profile.command):
        arg = profile.command[i]
        name = arg.removeprefix("--")
        if arg.startswith("--") and name in overrides:
            i += 1 if name in IMAGE_SWITCHES else 2
        else:
            command.append(arg)
            i += 1
    for name, value in overrides.items():
        if name in IMAGE_SWITCHES:
            if value:
                command.append("--" + name)
        else:
            for item in value if isinstance(value, list) else [value]:
                command.extend(("--" + name, str(item).replace("{", "{{").replace("}", "}}")))
    return profile.model_copy(update={"command": command}), files


def music_options(params, model, attachments, limit):
    fields = MUSIC_FIELDS.get(model, {})
    raw = {name: params.pop(name) for name in tuple(params) if name not in {"caption", "prompt", "duration", "lyrics", "seed"}}
    if set(raw) - fields.keys():
        raise HTTPException(400, "See native model capabilities for music option groups")
    result = {}
    for stage, opts in raw.items():
        result[stage] = object_value(opts, stage)
        for name, value in result[stage].items():
            codes = name in {"forced_semantic", "forced_acoustic"}
            valid_codes = isinstance(value, list) and len(value) <= 21000 and all(type(item) is int for item in value)
            if name not in fields[stage] or not (valid_codes if codes else scalar(value)):
                raise HTTPException(400, f"Unsupported music engine field {name}")
            if name == "sampler" and value not in ("euler", "pingpong"):
                raise HTTPException(400, "Stable Audio sampler must be euler or pingpong")
            if name == "task_type" and value not in ("text2music", "cover", "repaint", "extract", "lego", "complete"):
                raise HTTPException(400, "Unknown ACE-Step task_type")
    if set(attachments) - MUSIC_FILES.get(model, set()):
        raise HTTPException(400, "Unsupported music attachment for this engine")
    files = {key: (".wav", wav_bytes(value, limit)) for key, value in attachments.items()}
    if not files and result.get("synth_options", {}).get("task_type", "text2music") != "text2music":
        raise HTTPException(400, "This music task needs a source or reference audio upload")
    return result, files


def describe(config, profile):
    kind = profile.kind
    if kind == "audio-separation":
        from .audio_separation import describe as describe_audio
        return describe_audio(profile)
    if kind == "tts":
        spec = audio_spec(config, profile)
        voices, default = voice_profiles(profile)
        operations = ["speech", "encode_reference"] if profile.id == "zonos3-mini" else ["speech"]
        path_fields = {"speaker_embedding", "reference_codes"} if profile.id == "zonos3-mini" else {"cfm_noise"}
        return {"operations": operations, "voices": voices, "default_voice": default,
                "languages": spec.get("languages", []), "voice_design": profile.id == "voxcpm2",
                "stream_formats": ["sse", "audio"], "reference_wav_max_bytes": 5 * 2**20,
                "attachments": ["reference_audio", *sorted(path_fields)],
                "options": [item for item in spec.get("options", {}).get("request", []) if item.get("type") != "path"]}
    if kind == "stt":
        if profile.adapter == "whisperx":
            return {"operations": ["transcribe", "align"], "attachments": ["audio"], "fields": sorted(WHISPERX_FIELDS),
                    "timestamp_granularities": ["word", "segment", "char"], "alignment_languages": ["it", "en"],
                    "alignment_fields": ["language", "text", "segments"], "alignment_plain_text_max_seconds": 60}
        parakeet_chars = profile.id == "parakeet-v3" and alignment_worker(config) is not None
        return {"operations": ["transcribe", "diarize"] if "--diar-model" in profile.command else ["transcribe"],
                "attachments": ["audio"], "fields": sorted(ASR_FIELDS), "realtime": REALTIME,
                "timestamp_granularities": ["word", "segment", "char"] if parakeet_chars else ["word", "segment"],
                **({"alignment_languages": ["it", "en"], "character_alignment": "wav2vec2-ctc"} if parakeet_chars else {})}
    if kind == "image":
        limits = image_capabilities(profile)
        extra_options = {"sampling_preset", "lora_strength"} if profile.image_presets else set()
        return {"operations": ["image"], **limits,
                "engine_options": sorted(IMAGE_FLAGS | extra_options), "attachments":
                [key for key, mode in IMAGE_EDIT_MODES.items() if mode in limits["edit_modes"]]}
    if kind == "music":
        return {"operations": ["music"], "engine_options": {
            group: sorted(fields) for group, fields in MUSIC_FIELDS.get(profile.id, {}).items()},
            "attachments": sorted(MUSIC_FILES.get(profile.id, []))}
    if kind == "embeddings":
        return {"operations": ["embeddings"], "modalities": profile.embedding_modalities,
                **dimension_capabilities(profile)}
    return {"operations": ["chat", "tokenize", "detokenize"] if kind == "ocr" else
            ["chat", "completion", "tokenize", "detokenize"], "transport": "PrismML JSON"}
