import argparse
import base64
import json
import math
import os
from pathlib import Path
from urllib.request import Request, urlopen


def data_url(path, mime):
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def vectors(base, route, payload):
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("INFERENCE_BOX_API_KEY"):
        headers["Authorization"] = "Bearer " + token
    with urlopen(Request(base + route, json.dumps(payload).encode(), headers), timeout=240) as response:
        rows = json.load(response)["data"]
    return [row["embedding"] for row in sorted(rows, key=lambda row: row["index"])]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base", help="Inference Box base URL, excluding /v1")
    parser.add_argument("png", type=Path)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--text", default="Una descrizione di quello che mostrano l'immagine e l'audio")
    args = parser.parse_args()
    base = args.base.rstrip("/")
    model = "embeddinggemma-2"
    parameters = {
        "input": [
            args.text,
            {"content": [{"type": "image_url", "image_url": {"url": data_url(args.png, "image/png")}}]},
            {"content": [{"type": "input_audio", "input_audio": {"data": data_url(args.wav, "audio/wav")}}]},
        ],
        "dimensions": 768,
        "encoding_format": "float",
    }
    compatible = vectors(base, "/v1/embeddings", {"model": model, **parameters})
    native = vectors(base, "/v1/native/inference", {"model": model, "operation": "embeddings",
                                                    "parameters": parameters})
    if len(compatible) != 3 or len(native) != 3 or any(len(vector) != 768 for vector in compatible + native):
        raise ValueError("Unexpected embedding shape")
    text, image, audio = compatible

    def cosine(left, right):
        return math.fsum(a * b for a, b in zip(left, right)) / (math.hypot(*left) * math.hypot(*right))

    print(json.dumps({"dimensions": list(map(len, compatible)), "text_png_cosine": cosine(text, image),
                      "text_wav_cosine": cosine(text, audio),
                      "native_vs_openai": [cosine(a, b) for a, b in zip(compatible, native)]}, indent=2))


if __name__ == "__main__":
    main()
