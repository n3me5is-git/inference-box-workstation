import math
import re
from pathlib import Path

from fastapi import HTTPException
from PIL import Image

COMMON_RATIOS = ("1:1", "3:2", "2:3", "4:3", "3:4", "5:4", "4:5", "16:9", "9:16",
                 "21:9", "9:21", "7:4", "4:7")
COMPATIBLE_PRESETS = ((1024, 1024), (1536, 1024), (1024, 1536), (1792, 1024), (1024, 1792))
SIZE = re.compile(r"(\d{2,4})x(\d{2,4})")
ASPECT = re.compile(r"([1-9]\d?):([1-9]\d?)")


def ratio(width, height):
    divisor = math.gcd(width, height)
    return width // divisor, height // divisor


def largest_native(limits, w, h):
    w, h = ratio(w, h)
    step = limits.dimension_step
    scale = min(limits.max_dimension // (step * max(w, h)),
                math.isqrt(limits.max_pixels // (step * step * w * h))) * step
    candidate = (w * scale, h * scale)
    return candidate if limits.accepts(*candidate) else None


def format_size(size):
    return "x".join(map(str, size))


def image_size_plan(limits, requested, aspect, *, compatible=False):
    chosen_aspect = None
    if aspect not in (None, "auto"):
        match = ASPECT.fullmatch(aspect if isinstance(aspect, str) else "")
        if not match:
            raise HTTPException(400, "aspect_ratio must be WIDTH:HEIGHT or auto")
        chosen_aspect = ratio(*map(int, match.groups()))
    if requested in (None, "auto"):
        if not chosen_aspect:
            return limits.default_size, None
        native = largest_native(limits, *chosen_aspect)
        if native is None:
            raise HTTPException(400, "The model has no native size for this aspect ratio")
        return native, None
    match = SIZE.fullmatch(requested if isinstance(requested, str) else "")
    if not match:
        raise HTTPException(400, "size must be WIDTHxHEIGHT or auto")
    output = tuple(map(int, match.groups()))
    if chosen_aspect and (not all(output) or ratio(*output) != chosen_aspect):
        raise HTTPException(400, "size and aspect_ratio must have the same proportions")
    if limits.accepts(*output):
        return output, None
    if compatible and output in COMPATIBLE_PRESETS:
        native = largest_native(limits, *output)
        if native is not None and native[0] <= output[0]:
            return native, output
    raise HTTPException(400, f"Native dimensions must be {limits.min_dimension}–{limits.max_dimension}, "
                        f"in steps of {limits.dimension_step}, at most {limits.max_pixels} pixels")


def resize_png(path: Path, size):
    stage = path.with_suffix(".resized.png")
    try:
        with Image.open(path) as image:
            image.resize(size, Image.Resampling.LANCZOS).save(stage, format="PNG")
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)
