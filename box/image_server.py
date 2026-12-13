import base64
import math
import re
from pathlib import Path

CLI = "sd-cli_DP4a_AVX2.exe"
SERVER = "sd-server_DP4a_AVX2.exe"
MODEL_VALUES = {"--diffusion-model", "--vae", "--llm", "--backend", "--vae-tile-size", "--sigmas",
                "--lora-model-dir", "--lora-apply-mode"}
MODEL_SWITCHES = {"--offload-to-cpu", "--mmap", "--vae-tiling", "--diffusion-fa", "--dp4a"}
SAMPLE_VALUES = {
    "--steps": ("steps", int), "--cfg-scale": ("cfg_scale", float),
    "--negative-prompt": ("negative_prompt", str), "--clip-skip": ("clip_skip", int),
    "--sampling-method": ("sampler_name", str), "--scheduler": ("scheduler", str),
    "--strength": ("denoising_strength", float),
}
RUNTIME_VALUES = {"-p": "{prompt}", "--seed": "{seed}", "-H": "{height}", "-W": "{width}", "-o": "{output}"}


def request(config, profile, data, attachments):
    """Use the resident server for requests with an equivalent SDAPI representation."""
    cli, *args = profile.command
    if profile.adapter != "image-cli" or cli.replace("\\", "/").rsplit("/", 1)[-1] != CLI:
        return None
    executable = cli.removesuffix(CLI) + SERVER
    if not Path(executable.format_map(config.replacements())).is_file():
        return None
    command = [executable, "--listen-ip", "127.0.0.1", "--listen-port", "{port}"]
    payload = {key: data[key] for key in ("prompt", "width", "height", "seed")}
    lora_directory = None
    it = iter(args)
    try:
        for flag in it:
            if flag in MODEL_SWITCHES:
                command.append(flag)
            elif flag in MODEL_VALUES:
                value = next(it)
                command.extend((flag, value))
                if flag == "--lora-model-dir":
                    lora_directory = value
            elif flag in SAMPLE_VALUES:
                key, convert = SAMPLE_VALUES[flag]
                value = convert(next(it))
                if isinstance(value, float) and not math.isfinite(value):
                    return None
                if isinstance(value, str):
                    value = value.format_map({})
                payload[key] = value
            elif flag not in RUNTIME_VALUES or next(it) != RUNTIME_VALUES[flag]:
                return None
    except (StopIteration, ValueError, KeyError):
        return None

    if lora_directory and profile.image_presets:
        tagged = re.search(r" <lora:([a-zA-Z0-9_-]+):([0-9.e+-]+)>$", payload["prompt"])
        if tagged and any(preset.lora == tagged[1] for preset in profile.image_presets.values()):
            adapter = Path(lora_directory.format_map(config.replacements())) / (tagged[1] + ".safetensors")
            try:
                multiplier = float(tagged[2])
            except ValueError:
                return None
            if not adapter.is_file() or not 0 <= multiplier <= 2:
                return None
            payload["prompt"] = payload["prompt"][:tagged.start()]
            # SDAPI resolves LoRA IDs relative to the configured model directory.
            payload["lora"] = [{"path": adapter.name, "multiplier": multiplier, "is_high_noise": False}]
    if any("sd_cpp_extra_args" in payload.get(key, "").casefold() or "<lora:" in payload.get(key, "").casefold()
           for key in ("prompt", "negative_prompt")):
        return None
    source = ("--init-img", 0)
    mask = ("--mask", 0)
    route = "/sdapi/v1/txt2img"
    if attachments:
        if source not in attachments or attachments.keys() - {source, mask}:
            return None
        route = "/sdapi/v1/img2img"
        payload["init_images"] = [base64.b64encode(attachments[source][1]).decode("ascii")]
        if mask in attachments:
            payload["mask"] = base64.b64encode(attachments[mask][1]).decode("ascii")
    worker = profile.model_copy(update={"command": command, "health": "/v1/models"})
    return worker, route, payload
