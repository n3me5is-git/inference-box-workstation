import base64
import binascii
import math
import re
import struct

from fastapi import HTTPException


DATA_URI = re.compile(r"data:([^;,]+);base64,(.+)", re.DOTALL)
MEDIA_TYPES = {
    "image_url": "image",
    "input_audio": "audio",
    "input_video": "video",
    "video_url": "video",
}


def signature_matches(raw, modality):
    if modality == "image":
        return (raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM", b"8BPS"))
                or (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"))
    if modality == "audio":
        return (raw.startswith((b"fLaC", b"ID3")) or (len(raw) >= 3 and raw[0] == 255 and raw[1] & 224 == 224)
                or (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE"))
    return (raw[4:8] == b"ftyp" or raw.startswith(b"\x1a\x45\xdf\xa3")
            or (raw.startswith(b"RIFF") and raw[8:12] == b"AVI ")
            or raw.startswith((b"\x00\x00\x01\xba", b"OggS")))


def part_value(part, supported):
    if not isinstance(part, dict):
        raise HTTPException(400, "Invalid embedding content part")
    kind = part.get("type")
    if kind == "text" and isinstance(part.get("text"), str):
        return {"type": "text", "text": part["text"]}
    modality = MEDIA_TYPES.get(kind) if isinstance(kind, str) else None
    media = part.get(kind) if modality else None
    if modality not in supported or not isinstance(media, dict):
        raise HTTPException(400, "This profile does not support the supplied embedding content part")
    value = media.get("data", media.get("url"))
    if not isinstance(value, str):
        raise HTTPException(400, "Embedding media must be sent inline")
    match = DATA_URI.fullmatch(value)
    if match:
        mime, encoded = match.groups()
        if not mime.startswith(modality + "/"):
            raise HTTPException(400, "Media type does not match the embedding content part")
    elif "data" in media and kind != "image_url":
        encoded = value
    else:
        raise HTTPException(400, "Use an inline base64 data URI for embedding media")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(400, "Invalid base64 embedding media") from exc
    if len(raw) < 12 or not signature_matches(raw, modality):
        raise HTTPException(400, "Unsupported file format for embedding media")
    if modality == "image":
        return {"type": kind, kind: {"url": value}}
    canonical = "input_audio" if modality == "audio" else "input_video"
    return {"type": canonical, canonical: {"data": encoded}}


def input_value(value, supported):
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("content"), list) and value["content"]:
        return {"content": [part_value(part, supported) for part in value["content"]]}
    if isinstance(value, list) and value and all(type(token) is int and token >= 0 for token in value):
        return value
    raise HTTPException(400, "Use text, token IDs or a typed embedding content object")


def dimension_capabilities(profile):
    maximum = profile.embedding_dimensions
    if maximum is None:
        return {}
    minimum = profile.embedding_min_dimensions or maximum
    presets = sorted({minimum, maximum, *(value for value in (128, 256, 512, 768) if minimum <= value <= maximum)})
    return {"embedding_dimensions": maximum, "embedding_min_dimensions": minimum,
            "embedding_dimension_presets": presets, "embedding_revision": profile.embedding_revision}


def embedding_data(body, supported, dimensions=None, minimum=None):
    requested = body.get("dimensions")
    if "dimensions" in body and (type(requested) is not int or requested <= 0):
        raise HTTPException(400, "dimensions must be a positive integer")
    if requested is not None and dimensions is not None and not (minimum or dimensions) <= requested <= dimensions:
        supported_size = f"{minimum} to {dimensions}" if minimum and minimum < dimensions else str(dimensions)
        raise HTTPException(400, f"This model supports {supported_size} dimensions.")
    if body.get("encoding_format", "float") not in ("float", "base64"):
        raise HTTPException(400, "encoding_format must be float or base64")
    value = body.get("input")
    if isinstance(value, list) and value and not all(type(item) is int for item in value):
        value = [input_value(item, supported) for item in value]
    else:
        value = input_value(value, supported)
    return {"input": value, **{key: body[key] for key in ("encoding_format", "dimensions") if key in body}}


def embedding_result(payload, data, model, default_dimensions, minimum=None):
    rows = payload.get("data") if isinstance(payload, dict) else None
    inputs = data["input"]
    count = len(inputs) if isinstance(inputs, list) and not all(type(item) is int for item in inputs) else 1
    if not isinstance(rows, list) or len(rows) != count:
        raise HTTPException(502, "Embedding engine returned the wrong number of vectors")
    requested = data.get("dimensions")
    output_format = data.get("encoding_format", "float")
    seen = set()
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(502, "Embedding engine returned an invalid vector")
        index, vector = row.get("index"), row.get("embedding")
        if type(index) is not int or not 0 <= index < count or index in seen:
            raise HTTPException(502, "Embedding engine returned invalid vector indices")
        seen.add(index)
        try:
            if isinstance(vector, str):
                raw = base64.b64decode(vector, validate=True)
                vector = [item[0] for item in struct.iter_unpack("<f", raw)]
            if not isinstance(vector, list) or not vector or any(
                    type(value) not in (int, float) or not math.isfinite(value) for value in vector):
                raise ValueError("Invalid vector")
            width = len(vector)
            if minimum is not None and width != default_dimensions:
                raise HTTPException(502, "Embedding set does not match the model's declared native dimensions")
            if minimum is not None and requested is not None and requested < width:
                vector = vector[:requested]
                norm = math.hypot(*vector)
                if not norm or not math.isfinite(norm):
                    raise ValueError("Invalid norm after embedding truncation")
                vector = [value / norm for value in vector]
                width = len(vector)
            if requested is not None and width != requested:
                raise HTTPException(400, f"This model returned {width} dimensions. Remove dimensions or use {width}.")
            if default_dimensions is not None and requested is None and width != default_dimensions:
                raise HTTPException(502, "Embedding set does not match the model's declared dimensions")
            if output_format == "base64":
                vector = base64.b64encode(struct.pack(f"<{width}f", *vector)).decode("ascii")
        except (ValueError, OverflowError, struct.error) as exc:
            raise HTTPException(502, "Embedding engine returned malformed values") from exc
        result.append({"object": "embedding", "index": index, "embedding": vector})
    return {**payload, "object": "list", "model": model, "data": sorted(result, key=lambda row: row["index"])}
