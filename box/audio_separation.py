from fastapi import HTTPException

PATH = "/v1/audio/separations"
LIMIT_SECONDS = 900
STEMS = {
    "split-music": ("vocals", "instrumental"),
    "split-speakers": ("speaker_1", "speaker_2"),
    "denoise": ("clean",),
}


def describe(profile):
    task = profile.audio_operation
    stems = STEMS[task]
    return {
        "operations": [task], "attachments": ["audio"], "upload_endpoint": PATH,
        "input_formats": ["wav", "flac", "mp3"], "max_duration_seconds": LIMIT_SECONDS,
        "stems": list(stems), "default_stem": "all",
        "parameters": {"stem": {"enum": ["all", *stems], "default": "all"},
                       "result_format": {"enum": ["zip", "files"], "default": "zip"}},
        "result_formats": {"single": "audio/wav", "zip": "application/zip", "files": "audio/wav per stem"},
        "sample_rate": {"split-music": 44100, "split-speakers": 16000, "denoise": (
            48000 if profile.id == "mossformer2-se-48k" else 44100)}[task],
        "channels": 1 if profile.id.startswith("mossformer2-") else 2,
    }


def selection(profile, params):
    if set(params) - {"stem", "result_format"}:
        raise HTTPException(400, "The supported audio separation fields are stem and result_format")
    result_format = params.get("result_format", "zip")
    if result_format not in ("zip", "files"):
        raise HTTPException(400, "result_format must be zip or files")
    available = STEMS[profile.audio_operation]
    selected = params.get("stem", "all")
    if selected == "all":
        return available, result_format
    if selected not in available:
        raise HTTPException(400, f"Choose all or one of: {', '.join(available)}")
    return (selected,), result_format


def audio_format(header):
    if header.startswith((b"RIFF", b"RF64")) and header[8:12] == b"WAVE":
        return "wav"
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"ID3") or len(header) > 1 and header[0] == 255 and header[1] & 224 == 224:
        return "mp3"
    raise HTTPException(415, "Attach WAV, FLAC or MP3 audio")
