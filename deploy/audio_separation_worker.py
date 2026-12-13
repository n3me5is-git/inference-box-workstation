"""Inference Box audio worker. Arguments are resolved from the installed model profile."""

import argparse
from hashlib import sha256
from math import prod
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from types import ModuleType
import wave
from zipfile import ZipFile


def decode(args, destination):
    source_format = args.source.suffix[1:]
    if source_format not in {"wav", "flac", "mp3"}:
        raise ValueError("Unsupported audio format")
    # Read a local upload as a single audio stream. Embedded playlists and network inputs are excluded.
    with args.source.open("rb") as source:
        subprocess.run(
            [args.ffmpeg, "-nostdin", "-v", "error", "-f", source_format, "-protocol_whitelist", "pipe",
             "-i", "pipe:0", "-map", "0:a:0", "-t", str(args.max_seconds + 1), "-ac", str(args.channels),
             "-ar", str(args.rate), "-c:a", "pcm_s16le", str(destination)],
            stdin=source, check=True,
        )
    with wave.open(str(destination), "rb") as audio:
        seconds = audio.getnframes() / audio.getframerate()
    if not 0 < seconds <= args.max_seconds:
        raise ValueError(f"Audio duration must be between 0 and {args.max_seconds} seconds")
    return seconds


def install_hyperace():
    import torch
    from audio_separator.separator.uvr_lib_v5.roformer import bs_roformer

    path = Path(__file__).with_name("hyperace_architecture.py")
    source = path.read_bytes()
    if sha256(source).hexdigest() != "48571e20d70ea8f245cffc6afbfa279f62042e7ba16fbaa3fe43dd2cbc25e1db":
        raise ValueError("HyperACE architecture checksum differs")
    module = ModuleType("inference_box_hyperace")
    source = source.replace(
        b"from models.bs_roformer.attend import Attend",
        b"from audio_separator.separator.uvr_lib_v5.roformer.attend import Attend",
    )
    exec(compile(source, str(path), "exec"), module.__dict__)

    class BoundedAttention(module.Attend):
        def forward(self, q, k, v):
            if self.flash or not q.is_cuda:
                return super().forward(q, k, v)

            # Keep all keys in each softmax while bounding the FP32 score matrix.
            bytes_per_query = prod(q.shape[:-2]) * k.shape[-2] * q.element_size()
            queries_per_block = max(1, (64 * 2**20) // bytes_per_query)
            if queries_per_block >= q.shape[-2]:
                return super().forward(q, k, v)

            attend = super().forward
            blocks = (attend(block, k, v) for block in q.split(queries_per_block, dim=-2))
            return torch.cat(tuple(blocks), dim=-2)

    module.Attend = BoundedAttention

    class HyperACE(module.BSRoformer):
        def __init__(self, *, sage_attention=False, zero_dc=False, **kwargs):
            super().__init__(**kwargs)

    bs_roformer.BSRoformer = HyperACE


def roformer(args, source, directory):
    import torch
    from audio_separator.separator import Separator

    if args.hyperace:
        install_hyperace()

    class LocalSeparator(Separator):
        def download_model_files(self, model_filename):
            return model_filename, "MDXC", model_filename, str(args.weights), str(args.config)

        def load_model_data_from_yaml(self, yaml_config_filename):
            config = super().load_model_data_from_yaml(yaml_config_filename)
            config["model"]["flash_attn"] = False
            config["model"]["use_torch_checkpoint"] = False
            return config

    # Pascal uses FP32 GEMMs. Fixed batch size and the model's native window keep activation memory bounded.
    torch.set_num_threads(4)
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable for the RoFormer worker")
    torch.ones(1, device="cuda").add_(1)
    torch.cuda.reset_peak_memory_stats()
    separator = LocalSeparator(output_dir=str(directory), output_format="WAV", use_soundfile=True,
                               sample_rate=args.rate, model_file_dir=str(args.weights.parent),
                               mdxc_params={"batch_size": 1, "overlap": args.overlap})
    separator.load_model(args.weights.name)
    if separator.model_instance.torch_device.type != "cuda" or separator.effective_precision != "fp32":
        raise RuntimeError("RoFormer must run on CUDA FP32")
    names = {
        "Vocals": "vocals", "Instrumental": "instrumental", "Instrument": "instrumental", "Other": "instrumental",
        "Dry": "clean", "Clean": "clean", "No Noise": "clean",
    }
    if args.operation == "denoise":
        names["Vocals"] = "clean"
    separator.separate(str(source), custom_output_names=names)
    torch.cuda.synchronize()
    print(f"backend=cuda precision=fp32 peak_cuda_mib={torch.cuda.max_memory_reserved() / 2**20:.0f}", flush=True)


def mossformer(args, source, directory):
    command = [str(args.audio_cpp), "--family", "mossformer2", "--model", str(args.weights),
               "--backend", "cuda", "--audio", str(source), "--out-format", "pcm16", "--log"]
    if args.operation == "split-speakers":
        command.extend(["--task", "sep", "--out-dir", str(directory)])
    else:
        command.extend(["--task", "s2s", "--out", str(directory / "clean.wav")])
    subprocess.run(command, cwd=args.audio_cpp.parent, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--hyperace", action="store_true")
    parser.add_argument("--audio-cpp", type=Path)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--operation", choices=("split-music", "split-speakers", "denoise"), required=True)
    parser.add_argument("--stems", required=True)
    parser.add_argument("--result-format", choices=("zip", "files"), default="zip")
    parser.add_argument("--rate", type=int, required=True)
    parser.add_argument("--channels", type=int, choices=(1, 2), required=True)
    parser.add_argument("--max-seconds", type=int, required=True)
    parser.add_argument("--overlap", type=int, choices=(2, 4), default=2)
    args = parser.parse_args()
    os.environ["PATH"] = str(Path(args.ffmpeg).parent) + os.pathsep + os.environ.get("PATH", "")
    stems = args.stems.split(",")
    available = {"split-music": {"vocals", "instrumental"},
                 "split-speakers": {"speaker_1", "speaker_2"}, "denoise": {"clean"}}[args.operation]
    if not stems or set(stems) - available or len(stems) != len(set(stems)):
        parser.error("Invalid stem selection")

    start = time.perf_counter()
    with TemporaryDirectory(prefix="render-", dir=args.source.parent) as scratch:
        directory = Path(scratch)
        source = directory / "input.wav"
        seconds = decode(args, source)
        inference_start = time.perf_counter()
        if args.audio_cpp:
            mossformer(args, source, directory)
        else:
            roformer(args, source, directory)
        inference = time.perf_counter() - inference_start
        files = [directory / f"{stem}.wav" for stem in stems]
        for path in files:
            with wave.open(str(path), "rb") as audio:
                if not audio.getnframes():
                    raise ValueError("Engine produced an empty stem")
        if args.result_format == "files":
            for path in files[1:]:
                shutil.copyfile(path, args.output.with_suffix(f".{path.stem}.wav"))
            shutil.copyfile(files[0], args.output)
        elif len(files) == 1:
            shutil.copyfile(files[0], args.output)
        else:
            with ZipFile(args.output, "w") as archive:
                for path in files:
                    archive.write(path, path.name)
    print(f"audio_seconds={seconds:.3f} inference_seconds={inference:.3f} wall_seconds={time.perf_counter()-start:.3f}", flush=True)


if __name__ == "__main__":
    main()
