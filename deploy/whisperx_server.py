"""Local Whisper Large v3 and WhisperX Wav2Vec2 alignment for Inference Box."""

import argparse
import json
import logging
import math
import os
from pathlib import Path
import sys
import time
from wave import Error as WaveError


def configure_runtime():
    # Windows resolves CTranslate2's CUDA and cuDNN dependencies from the pinned PyTorch wheel.
    cuda_libraries = Path(sys.prefix) / "Lib/site-packages/torch/lib"
    handle = None
    if os.name == "nt" and cuda_libraries.is_dir():
        handle = os.add_dll_directory(str(cuda_libraries))
        os.environ["PATH"] = str(cuda_libraries) + os.pathsep + os.environ.get("PATH", "")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["NLTK_DATA"] = str(Path(__file__).with_name("nltk_data"))
    return handle


def model_server(model_dir, device):
    import ctranslate2
    from faster_whisper import WhisperModel

    compute = "int8_float32" if device == "cuda" else "int8"
    if compute not in ctranslate2.get_supported_compute_types(device):
        raise RuntimeError(f"CTranslate2 does not support {compute} on {device}")
    return WhisperModel(str(model_dir), device=device, compute_type=compute, cpu_threads=4,
                        num_workers=1, local_files_only=True)


def align_audio(model_dir, device, language, audio, segments, char):
    import torch
    import whisperx
    from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

    path = model_dir / "alignment" / language
    if not (path / "config.json").is_file():
        return None
    processor = Wav2Vec2Processor.from_pretrained(path, local_files_only=True)
    metadata = {"language": language, "type": "huggingface",
                "dictionary": {token.lower(): index for token, index in processor.tokenizer.get_vocab().items()}}
    model = Wav2Vec2ForCTC.from_pretrained(path, local_files_only=True).eval().to(device)
    try:
        return whisperx.align(segments, model, metadata, audio, device, return_char_alignments=char)
    finally:
        del model
        if device == "cuda":
            torch.cuda.empty_cache()


def timecode(value, delimiter):
    milliseconds = round(value * 1000)
    seconds, fraction = divmod(milliseconds, 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{delimiter}{fraction:03}"


def subtitle(form, segments):
    lines = ["WEBVTT", ""] if form == "vtt" else []
    delimiter = "," if form == "srt" else "."
    for index, row in enumerate(segments, 1):
        if form == "srt":
            lines.append(str(index))
        lines.extend([f"{timecode(row['start'], delimiter)} --> {timecode(row['end'], delimiter)}", row["text"].strip(), ""])
    return "\n".join(lines)


def app_for(model_dir, device, alignment_only=False):
    from fastapi import FastAPI, File, Form, HTTPException, UploadFile
    from fastapi.responses import PlainTextResponse
    from faster_whisper.audio import decode_audio

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    model = None if alignment_only else model_server(model_dir, device)

    @app.get("/health")
    def health():
        return {"status": "ok", "device": device}

    def read_audio(file):
        signature = file.file.read(12)
        file.file.seek(0)
        if not (signature.startswith((b"ID3", b"fLaC", b"OggS")) or
                (signature.startswith((b"RIFF", b"RF64")) and signature[8:12] == b"WAVE") or
                (len(signature) > 2 and signature[0] == 255 and signature[1] & 224 == 224)):
            raise HTTPException(415, "Attach WAV, MP3, FLAC or Ogg audio")
        started = time.perf_counter()
        try:
            audio = decode_audio(file.file, sampling_rate=16000)
        except (ValueError, OSError, WaveError) as error:
            raise HTTPException(400, "Unable to decode audio") from error
        duration = len(audio) / 16000
        if not 0 < duration <= 14400:
            raise HTTPException(400, "Audio must be nonempty and at most four hours")
        return audio, duration

    @app.post("/align")
    def align(file: UploadFile = File(), language: str = Form(...),
              segments_json: str | None = Form(None, max_length=2_000_000),
              text: str | None = Form(None, max_length=100_000)):
        if language not in {"it", "en"}:
            raise HTTPException(422, "Character alignment is available in Italian and English")
        if (segments_json is None) == (text is None):
            raise HTTPException(400, "Provide one transcript text or a list of timed segments")
        audio, duration = read_audio(file)
        if text is not None and duration > 60:
            raise HTTPException(422, "For audio over 60 seconds, provide timed transcript segments")
        try:
            segments = ([{"text": text.strip(), "start": 0.0, "end": duration}]
                        if text is not None else json.loads(segments_json))
            if not isinstance(segments, list):
                raise ValueError()
            for segment in segments:
                start, end = segment["start"], segment["end"]
                if (not isinstance(segment["text"], str) or not segment["text"].strip() or not math.isfinite(start)
                        or not math.isfinite(end) or not 0 <= start < end):
                    raise ValueError()
        except (ValueError, KeyError, TypeError) as error:
            raise HTTPException(400, "Invalid transcript segments") from error
        if not segments:
            return {"characters": [], "words": [], "segments": [], "language": language, "duration": duration}
        if any(segment["start"] >= duration or segment["end"] > duration + 0.1 for segment in segments):
            raise HTTPException(400, "Transcript segments exceed the audio duration")
        aligned = align_audio(model_dir, device, language, audio, segments, True)
        if aligned is None:
            raise HTTPException(422, f"No character aligner installed for {language}")
        return {"characters": [char for row in aligned["segments"] for char in row.get("chars", [])],
                "segments": aligned["segments"], "words": aligned["word_segments"],
                "language": language, "duration": duration}

    @app.post("/v1/audio/transcriptions")
    def transcribe(file: UploadFile = File(), language: str | None = Form(None),
                   response_format: str = Form("json"),
                   granularity: list[str] | None = Form(None, alias="timestamp_granularities[]"),
                   beam_size: int = Form(5, ge=1, le=10), vad_filter: bool = Form(True),
                   prompt: str | None = Form(None, max_length=2048),
                   initial_prompt: str | None = Form(None, max_length=2048),
                   hotwords: str | None = Form(None, max_length=2048),
                   condition_on_previous_text: bool = Form(False),
                   temperature: float | None = Form(None, ge=0, le=1),
                   task: str = Form("transcribe")):
        if model is None:
            raise HTTPException(404, "This worker only aligns an existing transcript")
        if response_format not in {"json", "verbose_json", "text", "srt", "vtt"}:
            raise HTTPException(400, "Unsupported WhisperX response format")
        requested = set(granularity or ["word", "segment"])
        if requested - {"word", "segment", "char"}:
            raise HTTPException(400, "Timestamp granularity must be word, segment or char")
        if task not in {"transcribe", "translate"} or (task == "translate" and "char" in requested):
            raise HTTPException(400, "For translation use segment timing. Character alignment requires original speech.")
        if prompt and initial_prompt and prompt != initial_prompt:
            raise HTTPException(400, "Use only one guide prompt")
        started = time.perf_counter()
        audio, duration = read_audio(file)
        try:
            decoding = {"temperature": temperature} if temperature is not None else {}
            phrases, info = model.transcribe(audio, language=language or None, beam_size=beam_size, task=task,
                                             vad_filter=vad_filter, initial_prompt=initial_prompt or prompt,
                                             hotwords=hotwords, condition_on_previous_text=condition_on_previous_text,
                                             **decoding)
            raw = [{"text": phrase.text, "start": phrase.start, "end": phrase.end} for phrase in phrases]
        except ValueError as error:
            raise HTTPException(400, "Invalid Whisper language or audio parameters") from error
        text = "".join(row["text"] for row in raw).strip()
        torch_device = device
        wants_ctc = task == "transcribe" and (response_format == "verbose_json" or "char" in requested)
        align_start = time.perf_counter()
        aligned = align_audio(model_dir, torch_device, info.language, audio, raw, "char" in requested) if raw and wants_ctc else None
        if "char" in requested and raw and aligned is None:
            raise HTTPException(422, f"No character aligner installed for {info.language}")
        segments = aligned["segments"] if aligned else raw
        logging.info("whisperx device=%s audio_s=%.3f asr_s=%.3f alignment_s=%.3f", device, duration,
                     align_start - started, time.perf_counter() - align_start)
        if response_format in {"srt", "vtt"}:
            mime = "text/vtt" if response_format == "vtt" else "application/x-subrip"
            return PlainTextResponse(subtitle(response_format, segments), media_type=mime)
        if response_format == "text":
            return PlainTextResponse(text)
        if response_format == "json" and "char" not in requested:
            return {"text": text}
        result = {"text": text, "language": info.language, "duration": duration,
                  "alignment": {"applied": aligned is not None, "method": "wav2vec2-ctc" if aligned else None}}
        if "segment" in requested:
            result["segments"] = segments
        if "word" in requested:
            result["words"] = aligned["word_segments"] if aligned else []
        if "char" in requested:
            result["characters"] = [char for row in segments for char in row.get("chars", [])]
        return result

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cuda")
    parser.add_argument("--alignment-only", action="store_true")
    args = parser.parse_args()
    cuda_path = configure_runtime()
    try:
        import uvicorn

        app = app_for(args.model_dir, args.device, args.alignment_only)
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
    finally:
        if cuda_path:
            cuda_path.close()


if __name__ == "__main__":
    main()
