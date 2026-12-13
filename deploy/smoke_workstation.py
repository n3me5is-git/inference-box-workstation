import argparse
import base64
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import httpx


def smoke(client, path, body=None, *, files=None, form=None):
    start = time.monotonic()
    if files:
        response = client.post(path, files=files, data=form)
    elif body is None:
        response = client.get(path)
    else:
        response = client.post(path, json=body)
    if not response.is_success:
        print(f"FAIL {path} {response.status_code} {response.text[:400]}", flush=True)
        return None
    print(f"OK {path} {time.monotonic() - start:.2f} s", flush=True)
    return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(r"C:\Inference Box"))
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--media", action="store_true")
    parser.add_argument("--additional-llm", action="store_true")
    parser.add_argument("--search", action="store_true")
    parser.add_argument("--exe", type=Path)
    args = parser.parse_args()
    home = Path(__file__).resolve().parent.parent
    tray_key = secrets.token_urlsafe(34)
    launcher = [str(args.exe)] if args.exe else [sys.executable, "-m", "box"]
    with httpx.Client(base_url="http://127.0.0.1:8780", timeout=300, trust_env=False) as client:
        try:
            response = client.get("/health", timeout=1)
            if response.status_code == 200:
                raise SystemExit("Port 8780 is already in use by a running gateway")
        except httpx.RequestError:
            pass
        worker = subprocess.Popen(
            [*launcher, "--serve", "--home", str(home), "--root", str(args.root)],
            cwd=home, env={**os.environ, "INFERENCE_BOX_TRAY_KEY": tray_key},
        )
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if worker.poll() is not None:
                    raise SystemExit(f"Server exited: {worker.returncode}")
                try:
                    if client.get("/health", timeout=1).status_code == 200:
                        break
                except httpx.RequestError:
                    pass
                time.sleep(.3)
            else:
                raise SystemExit("Server did not start")
            panel = httpx.get("http://127.0.0.1:8781/", auth=("admin", "admin"), trust_env=False)
            strict = httpx.get("http://127.0.0.1:8782/v1/models", trust_env=False)
            assert panel.is_success and strict.status_code == 401
            print("OK admin and isolated tunnel listener", flush=True)
            available = smoke(client, "/v1/models")
            print("Models", len(available.json()["data"]), flush=True)
            passed = []
            models = ["bonsai-9b", "gemma-e4b", "qwen4-unsloth"] if args.additional_llm else ["bonsai-9b"]
            for model in models:
                output = smoke(client, "/v1/chat/completions",
                               {"model": model, "messages": [{"role": "user", "content": "Rispondi con una frase breve in italiano."}],
                                "max_tokens": 40, "temperature": 0.1})
                passed.append(bool(output and output.json().get("choices")))
                if output:
                    usage = output.json().get("usage", {})
                    print(f"{model}: total_tokens={usage.get('total_tokens')}", flush=True)
            for mode in ("cpu", "gpu"):
                output = smoke(client, "/v1/embeddings",
                               {"model": "embeddinggemma-2-" + mode, "input": "Ricerca di documenti"})
                dimensions = len(output.json()["data"][0]["embedding"]) if output else 0
                print(f"Embedding {mode}: {dimensions} dimensions", flush=True)
                passed.append(dimensions > 0)
            if args.audio:
                with args.audio.open("rb") as file:
                    response = smoke(client, "/v1/audio/transcriptions", files={"file": (args.audio.name, file, "audio/wav")},
                                     form={"model": "parakeet-v3-gpu", "response_format": "verbose_json", "language": "it"})
                passed.append(bool(response and response.json().get("text")))
                if response:
                    print("STT keys", sorted(response.json()), flush=True)
            if args.search:
                for name, arguments in (("fetch", {"url": "https://example.com"}),
                                        ("duckduckgo_search", {"query": "Albert Einstein", "count": 2})):
                    response = smoke(client, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                      "params": {"name": name, "arguments": arguments}})
                    ok = response and "content" in response.json().get("result", {}) and not response.json()["result"].get("isError")
                    print(f"MCP {name}: {'OK' if ok else 'FAIL'}", flush=True)
                    passed.append(bool(ok))
                result = smoke(client, "/augment/search", {"query": "Pascal NVIDIA CUDA", "count": 2})
                passed.append(bool(result and result.json().get("results")))
            if args.media:
                for model in ("zonos3-mini", "voxcpm2"):
                    response = smoke(client, "/v1/audio/speech", {"model": model, "input": "Finalmente sei arrivato!"})
                    passed.append(bool(response and response.content.startswith(b"RIFF")))
                response = smoke(client, "/v1/images/generations",
                                 {"model": "z-image-turbo-dp4a", "size": "256x256", "prompt": "Faro rosso di notte."})
                passed.append(bool(response and base64.b64decode(response.json()["data"][0]["b64_json"]).startswith(b"\x89PNG")))
                response = smoke(client, "/audio/queue",
                                 {"model": "ace-step-1.5", "duration": 8, "prompt": "Solo piano, ambient, semplice."})
                good = False
                if response:
                    job = response.json()["queue_id"]
                    deadline = time.monotonic() + 240
                    while time.monotonic() < deadline:
                        data = client.get("/v1/jobs/" + job).json()
                        if data["status"] in {"completed", "failed", "cancelled"}:
                            if data["status"] == "completed":
                                good = client.get(data["result"]["url"]).content.startswith(b"RIFF")
                            print(f"Music {data['status']}: {data.get('error', '')}", flush=True)
                            break
                        time.sleep(2)
                    client.post("/audio/complete", json={"queue_id": job})
                passed.append(good)
            if not all(passed):
                raise SystemExit("At least one smoke check failed")
        finally:
            try:
                httpx.post("http://127.0.0.1:8781/tray/shutdown", headers={"X-Tray-Key": tray_key},
                           trust_env=False, timeout=3)
                worker.wait(timeout=15)
            except (subprocess.TimeoutExpired, httpx.RequestError):
                worker.terminate()
                worker.wait(timeout=5)


if __name__ == "__main__":
    main()
