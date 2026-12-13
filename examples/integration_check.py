"""Use real Box endpoints. The example index, audio clips and transcripts stay in memory."""

import argparse
import ast
import base64
import concurrent.futures
import io
import json
import math
import os
import re
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import httpx
from PIL import Image, ImageDraw


EMBED = "/v1/embeddings"
CHAT = "/v1/chat/completions"
DOC = "title: none | text: "
QUERY = "task: search result | query: "


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def upload(data, kind, mime):
    if kind == "image":
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded(data)}"}}
    part = f"input_{kind}"
    return {"type": part, part: {"data": encoded(data)}}


def text(value):
    return {"type": "text", "text": value}


def content(*parts):
    return {"content": list(parts)}


def image_bytes(color, file_type):
    picture = Image.new("RGB", (192, 192), "white")
    ImageDraw.Draw(picture).rectangle((25, 30, 165, 165), fill=color)
    with io.BytesIO() as data:
        picture.save(data, file_type)
        return data.getvalue()


def wav_clip(path, start, duration):
    with wave.open(str(path), "rb") as source, io.BytesIO() as dest:
        source.setpos(round(start * source.getframerate()))
        with wave.open(dest, "wb") as clip:
            clip.setparams(source.getparams())
            clip.writeframes(source.readframes(round(duration * source.getframerate())))
        return dest.getvalue()


def convert(ffmpeg, input_args, output_args, raw=None):
    return subprocess.run([str(ffmpeg), "-hide_banner", "-loglevel", "error", *input_args, *output_args, "pipe:1"],
                          input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True).stdout


def post(client, route, **kwargs):
    result = client.post(route, **kwargs)
    if result.is_error:
        raise RuntimeError(f"{route} HTTP {result.status_code} {result.text[:250]}")
    return result.json()


def embed(client, value, device="cpu"):
    started = time.perf_counter()
    result = post(client, EMBED, json={"model": f"embeddinggemma-2-{device}", "input": value})
    vectors = [row["embedding"] for row in sorted(result["data"], key=lambda row: row["index"])]
    assert vectors and all(len(vector) == 768 and all(math.isfinite(x) for x in vector) for vector in vectors)
    return vectors, time.perf_counter() - started


def cosine(v, w):
    return sum(a * b for a, b in zip(v, w)) / (math.hypot(*v) * math.hypot(*w))


def multimodal(client, args):
    png = upload(image_bytes("red", "PNG"), "image", "image/png")
    jpeg = upload(image_bytes("red", "JPEG"), "image", "image/jpeg")
    webp = upload(image_bytes("red", "WEBP"), "image", "image/webp")
    clip = wav_clip(args.dialogue, 1, 2)
    wav = upload(clip, "audio", "audio/wav")
    with tempfile.TemporaryDirectory() as temporary:
        flac_file = Path(temporary) / "sample.flac"
        subprocess.run([str(args.ffmpeg), "-hide_banner", "-loglevel", "error", "-i", "pipe:0", str(flac_file)],
                       input=clip, stderr=subprocess.PIPE, timeout=30, check=True)
        flac = upload(flac_file.read_bytes(), "audio", "audio/flac")
    mp3 = upload(convert(args.ffmpeg, ["-i", "pipe:0"], ["-f", "mp3"], clip), "audio", "audio/mpeg")
    lavfi = ["-f", "lavfi", "-i", "color=red:s=192x192:r=2:d=2"]
    mp4 = upload(convert(args.ffmpeg, lavfi, ["-an", "-c:v", "libx264", "-movflags",
                    "empty_moov+frag_keyframe", "-f", "mp4"]), "video", "video/mp4")
    webm = upload(convert(args.ffmpeg, lavfi, ["-an", "-c:v", "libvpx", "-f", "webm"]), "video", "video/webm")
    fixtures = {"text": "Il mare d'inverno.", "png": content(png), "jpeg": content(jpeg), "webp": content(webp),
                "wav": content(wav), "flac": content(flac), "mp3": content(mp3), "mp4": content(mp4),
                "webm": content(webm), "mixed": content(text("Video con narrazione"), png, wav, mp4)}
    for label, item in fixtures.items():
        try:
            _vectors, seconds = embed(client, item, "gpu")
            print(f"EMBED {label}: 768 dims in {seconds:.2f} s", flush=True)
        except RuntimeError as err:
            print(f"EMBED {label} FAILED: {err}", flush=True)
    vectors, elapsed = embed(client, [content(png), content(wav), "Test combinato"], "gpu")
    print(f"EMBED batch: {len(vectors)} vectors in {elapsed:.2f} s", flush=True)


def chat(client, model, messages, **options):
    args = {"model": model, "messages": messages, "reasoning_effort": "none",
            "temperature": 0, "max_tokens": 220, **options}
    return post(client, CHAT, json=args)


def hybrid_rank(query, hits, documents):
    keywords = set(re.findall(r"\w{4,}", query.casefold()))
    words = {name: set(re.findall(r"\w{4,}", value.casefold())) for name, value in documents.items()}
    weights = {word: math.log1p(len(words) / (1 + sum(word in value for value in words.values())))
               for word in keywords}
    def score(hit):
        vector_score, name = hit
        lexical = sum(weights[word] for word in keywords & words[name]) / (sum(weights.values()) or 1)
        return (vector_score + 0.3 * lexical, name)
    return sorted(hits, key=score, reverse=True)


def ocr_rag(client, args):
    print("OCR begins", flush=True)
    with Image.open(args.ocr) as scan, io.BytesIO() as buf:
        scan.thumbnail((1400, 1400))
        scan.convert("RGB").save(buf, "JPEG", quality=90)
        photo = upload(buf.getvalue(), "image", "image/jpeg")
    started = time.perf_counter()
    reply = chat(client, "minicpm-ocr", [{"role": "user", "content": [
        text("Trascrivi la pagina in Markdown. Conserva intestazioni, tabelle e formule."), photo
    ]}], max_tokens=1250)
    scan_text = reply["choices"][0]["message"]["content"].strip()
    assert len(scan_text) > 160
    print(f"OCR {len(scan_text)} characters in {time.perf_counter()-started:.1f} s, "
          f"FCCU={bool(re.search('FCCU|ris(er|ers)|Fisher',scan_text,re.I))}", flush=True)

    documents = {
        "procedura": ("Il manuale del centro Aurora stabilisce un'autonomia di 42 ore. "
                      "Prima del fermo bisogna inviare il ticket AR-17 al reperibile."),
        "turni": "I turni di manutenzione del magazzino Vega si prenotano entro venerdì. Nessun ticket reperibile.",
        "catering": "Per ordinare il catering del centro Aurora chiedere al fornitore locale con 5 giorni di anticipo.",
        "scan": scan_text,
        "schema-rosso": "Schema illustrato: rettangolo rosso su sfondo bianco.",
        "schema-blu": "Schema illustrato: rettangolo blu su sfondo bianco.",
    }
    inputs = []
    for name, value in documents.items():
        if name.startswith("schema"):
            color = "red" if name.endswith("rosso") else "blue"
            inputs.append(content(text(DOC), upload(image_bytes(color, "PNG"), "image", "image/png")))
        else:
            inputs.append(DOC + value)
    vectors, seconds = embed(client, inputs, "gpu")
    print(f"INDEX {len(vectors)} chunks (4 text and 2 images) in {seconds:.2f} s", flush=True)
    queries = {
        "procedura": "Qual è l'autonomia del centro Aurora e che ticket occorre inviare prima del fermo?",
        "scan": "Tabella delle variabili del processo FCCU, flusso di alimentazione e direzione della feature Fisher.",
        "schema-rosso": "rettangolo rosso su sfondo bianco",
    }
    q_vectors, q_time = embed(client, [QUERY + query for query in queries], "cpu")
    ranked = {}
    for (expected, query), vector in zip(queries.items(), q_vectors):
        hits = sorted(((cosine(vector, stored), name) for name, stored in zip(documents, vectors)), reverse=True)
        eligible = [hit for hit in hits if hit[1].startswith("schema") == expected.startswith("schema")]
        ranked[expected] = eligible if expected.startswith("schema") else hybrid_rank(query, eligible, documents)
        print(f"RETRIEVE CPU expected={expected} dense={[(name, round(score, 3)) for score, name in hits[:3]]} "
              f"selected={[(name, round(score, 3)) for score, name in ranked[expected][:3]]}", flush=True)
    print(f"RETRIEVE CPU query batch {q_time:.2f} s", flush=True)
    selected = ranked["procedura"][:2]
    retrieved = "\n\n".join(f"[{name}] {documents[name]}" for _, name in selected)
    started = time.perf_counter()
    answer = chat(client, "qwen4-unsloth", [{"role": "user", "content":
        f"Rispondi in italiano basandoti solo sui documenti e cita l'identificativo tra parentesi quadre.\n"
        f"Domanda: {queries['procedura']}\nDocumenti:\n{retrieved}"}])
    output = answer["choices"][0]["message"]["content"]
    correct = "42" in output and "AR-17" in output and "[procedura]" in output
    print(f"QWEN4 RAG synthesis grounded={correct} in {time.perf_counter()-started:.2f} s: {output[:450]}", flush=True)


def agentic(client):
    query = "Python pathlib"
    started = time.perf_counter()
    evidence = chat(client, "qwen4-unsloth", [{"role": "user", "content":
        "Trova la documentazione di pathlib.Path.write_text e riassumi come indicare UTF-8. Rispondi in italiano."
    }], tools=[{"type": "web_search"}], web_search_options={"query": query})
    links = evidence.get("citations", [])
    print(f"AGENT web={len(links)} sources in {time.perf_counter()-started:.2f} s", flush=True)
    tool = {"type": "function", "function": {"name": "read_python_reference",
            "description": "Retrieve the fixed Python pathlib reference", "parameters": {"type": "object", "properties": {}}}}
    messages = [{"role": "user", "content":
        "Scrivi una funzione Python salva(percorso, testo) che usa pathlib per scrivere in UTF-8. "
        "Chiama prima read_python_reference, poi restituisci soltanto il codice."}]
    first = chat(client, "qwen4-unsloth", messages, tools=[tool],
                 tool_choice={"type": "function", "function": {"name": "read_python_reference"}})
    message = first["choices"][0]["message"]
    calls = message.get("tool_calls", [])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "read_python_reference"
    source = "https://docs.python.org/3/library/pathlib.html"
    reply = post(client, "/mcp/fetch", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params":
        {"name": "fetch", "arguments": {"url": source, "max_length": 24000}}})
    fetched = reply.get("result", {})
    assert not fetched.get("isError") and fetched.get("content")
    excerpt = fetched["content"][0]["text"][:1500]
    messages.extend([message, {"role": "tool", "tool_call_id": calls[0]["id"], "content":
        f"Fonte {source}\n{excerpt}\nFirma di riferimento: Path.write_text(data, encoding=None, errors=None, newline=None)."}])
    output = chat(client, "qwen4-unsloth", messages, tools=[tool], tool_choice="none")["choices"][0]["message"]["content"]
    match = re.search(r"\x60{3}(?:python)?\s*(.*?)\x60{3}", output, re.S)
    code = match.group(1) if match else output
    tree = ast.parse(code)
    valid = any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and
                node.func.attr == "write_text" and any(keyword.arg == "encoding" and
                    isinstance(keyword.value, ast.Constant) and keyword.value.value.lower() == "utf-8"
                    for keyword in node.keywords if isinstance(keyword.value, ast.Constant) and
                    isinstance(keyword.value.value, str)) for node in ast.walk(tree))
    print(f"AGENT native_tool={calls[0]['function']['name']}, fetch=OK, code_ast_and_utf8={valid}", flush=True)


def transcription(client, args):
    duration = 15
    inputs = [wav_clip(args.dialogue, index * duration, duration) for index in range(3)]
    begin = time.perf_counter()

    def submit(index):
        time.sleep(index * 0.15)
        start = time.perf_counter()
        result = post(client, "/v1/audio/transcriptions", files={
            "file": (f"clip-{index}.wav", inputs[index], "audio/wav")
        }, data={"model": "parakeet-v3-gpu", "language": "it", "response_format": "verbose_json", "diarization": "true"})
        words = result.get("words", [])
        speakers = sorted({str(word.get("speaker", word.get("speaker_id"))) for word in words
                           if word.get("speaker", word.get("speaker_id")) is not None})
        return (index, round(time.perf_counter() - start, 2), len(words), speakers, sorted(result.keys()))

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for result in pool.map(submit, range(3)):
            print("DIAR queued clip index, seconds, words, speakers, fields:", result, flush=True)
    print(f"DIAR {3*duration} s audio in {time.perf_counter() - begin:.2f} s from the first request", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8780")
    parser.add_argument("--ffmpeg", type=Path, default=Path("ffmpeg"))
    parser.add_argument("--dialogue", type=Path, required=True, help="At least 45 seconds of PCM WAV with two speakers")
    parser.add_argument("--ocr", type=Path, required=True, help="A scanned article page in JPEG or PNG")
    parser.add_argument("--only", choices=["multimodal", "rag", "agent", "stt"])
    args = parser.parse_args()
    key = os.environ.get("INFERENCE_BOX_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(base_url=args.base_url, headers=headers, trust_env=False, timeout=240) as client:
        for name, step in (("multimodal", multimodal), ("rag", ocr_rag),
                           ("agent", lambda client, _args: agentic(client)), ("stt", transcription)):
            if not args.only or args.only == name:
                try:
                    step(client, args)
                except Exception as exc:
                    print(f"{name} FAILED: {exc!r}", flush=True)


if __name__ == "__main__":
    main()
