import re
from dataclasses import dataclass

PATH = "/v1/ffmpeg"
PAGE = 512 * 1024
CACHE_PAGES = 32
FORMATS = {"mp4", "matroska", "webm", "mpegts", "mov", "ogg", "mp3", "adts", "flac", "nut",
           "wav", "rawvideo", "image2pipe", "srt", "ass", "null"}
DEMUXERS = {"mp4": "mov", "m4v": "mov", "mov": "mov", "mkv": "matroska",
            "webm": "matroska", "ts": "mpegts", "m2ts": "mpegts", "avi": "avi", "m4a": "mov",
            "flac": "flac", "wav": "wav", "mp3": "mp3", "aac": "aac", "ogg": "ogg", "oga": "ogg",
            "opus": "ogg", "nut": "nut", "srt": "srt", "ass": "ass", "png": "png_pipe",
            "jpeg": "jpeg_pipe", "jpg": "jpeg_pipe"}
SOURCE_FORMATS = set(DEMUXERS.values()) | {"rawvideo", "image2pipe", "s16le", "f32le", "ivf", "h264", "hevc",
                                          "mp4", "m4a", "webm", "mpjpeg"}
CODECS = {"copy", "libx264", "libx265", "h264_nvenc", "hevc_nvenc", "libvpx-vp9",
          "aac", "libopus", "opus", "vorbis", "libvorbis", "mp3", "libmp3lame",
          "pcm_s16le", "pcm_s24le", "pcm_f32le", "flac", "pcm_s32le", "rawvideo", "ffv1",
          "png", "mjpeg", "prores", "prores_ks", "dnxhd", "h264", "hevc", "av1",
          "libaom-av1", "libsvtav1", "mpeg4", "ac3", "eac3", "mov_text", "srt", "subrip", "ass"}
SWITCHES = {"-an", "-vn", "-sn", "-dn", "-nostats", "-stats", "-hide_banner",
            "-accurate_seek", "-noaccurate_seek", "-copyts", "-start_at_zero", "-shortest",
            "-bitexact", "-re", "-autorotate", "-noautorotate"}
VALUES = {"-ss", "-t", "-to", "-r", "-ar", "-ac", "-s", "-threads", "-map",
          "-frames:v", "-frames:a", "-crf", "-cq", "-rc", "-g", "-preset", "-profile:v",
          "-b:v", "-b:a", "-maxrate", "-bufsize", "-pix_fmt", "-loglevel", "-v",
          "-hwaccel", "-hwaccel_output_format", "-progress", "-map_metadata", "-map_chapters",
          "-filter_threads", "-filter_complex_threads", "-stats_period", "-fps_mode", "-vsync",
          "-thread_queue_size", "-probesize", "-analyzeduration", "-stream_loop", "-itsoffset",
          "-video_size", "-framerate", "-pixel_format", "-sample_fmt", "-aframe", "-vframes", "-q:v",
          "-q:a", "-tune", "-level", "-level:v", "-tag:v", "-tag:a", "-bf", "-refs", "-gpu",
          "-spatial_aq", "-temporal_aq", "-aq-strength", "-rc-lookahead", "-multipass",
          "-no-scenecut", "-forced-idr", "-zerolatency", "-color_range", "-color_primaries",
          "-color_trc", "-colorspace", "-avoid_negative_ts", "-max_muxing_queue_size",
          "-fflags", "-flags", "-disposition", "-f", "-channel_layout", "-ch_layout"}
CODEC_OPTIONS = {"-c", "-codec", "-c:v", "-c:a", "-c:s", "-codec:v", "-codec:a", "-codec:s",
                 "-vcodec", "-acodec", "-scodec"}
SAFE_VALUE = re.compile(r"[A-Za-z0-9_:?+.,\-]{1,64}")
KEYFRAME_EXPRESSION = re.compile(r"[A-Za-z0-9_+*:,()./\-]{1,256}")
OUTPUT = "@output"
FILTER_OPTIONS = {"-vf", "-af", "-filter", "-filter:v", "-filter:a", "-filter_complex"}
FILTERS = frozenset("""
    abuffer acompressor acrossfade adelay aecho afade aformat agate alimiter amerge amix anull anullsrc apad
    areverse aresample asetpts asplit atempo atrim bass channelmap channelsplit compand dynaudnorm
    equalizer highpass lowpass loudnorm pan silencedetect silenceremove treble volume volumedetect
    avgblur bwdif colorspace concat crop decimate dejudder delogo eq fade fieldmatch format fps gblur
    hflip hstack hwdownload hwmap hwupload hwupload_cuda idet interlace lut lutyuv negate null overlay
    overlay_cuda pad reverse rotate scale scale_cuda setdar setfield setpts setsar showinfo
    split tblend telecine thumbnail tile tpad transpose trim unsharp vflip vstack yadif yadif_cuda zscale
""".split()) - {"abuffer"}
FILTER_CHARS = re.compile(r"[A-Za-z0-9_ .,:+*/=()?'%\[\];<>!@|\-]{1,4096}")
LABEL = re.compile(r"(?:\s*\[[A-Za-z0-9_:]{1,64}\]\s*)*")
FILTER_NAME = re.compile(r"([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?\s*(?==|\[|$)")
PROBES = {"-version", "-buildconf", "-encoders", "-decoders", "-formats", "-muxers", "-demuxers",
          "-hwaccels", "-filters", "-pix_fmts", "-sample_fmts"}
MAX_INPUTS = 4
MAX_OUTPUTS = 4


def valid_filtergraph(value):
    if not FILTER_CHARS.fullmatch(value):
        return False
    start = 0
    quoted = False
    for stop, char in enumerate(value + ";"):
        if char == "'":
            quoted = not quoted
        if char not in ",;" or quoted:
            continue
        segment = value[start:stop].strip()
        start = stop + 1
        prefix = LABEL.match(segment)
        name = FILTER_NAME.match(segment, prefix.end())
        if name is None or name[1] not in FILTERS:
            return False
    return not quoted


def option_type(flag):
    if flag in SWITCHES:
        return "flag"
    flag = re.sub(r":\d{1,2}$", "", flag)
    if flag in FILTER_OPTIONS:
        return "filter"
    if flag in CODEC_OPTIONS:
        return "codec"
    if flag in VALUES:
        return "value"
    if flag == "-force_key_frames":
        return "keyframes"
    if flag in {"-metadata", "-metadata:s", "-metadata:s:v", "-metadata:s:a", "-metadata:s:s"}:
        return "metadata"
    return None


def validate_value(flag, kind, value):
    if not isinstance(value, str):
        return False
    if kind == "filter":
        return valid_filtergraph(value)
    if kind == "metadata":
        return bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}=[^\x00\r\n]{0,1024}", value))
    if kind == "keyframes":
        return bool(KEYFRAME_EXPRESSION.fullmatch(value))
    if flag == "-map" and value.startswith("["):
        return bool(re.fullmatch(r"\[[A-Za-z0-9_:]{1,64}\]", value))
    if not SAFE_VALUE.fullmatch(value):
        return False
    if kind == "codec":
        return value in CODECS
    limits = {"-progress": {"pipe:1", "pipe:2"}, "-hwaccel": {"auto", "none", "cuda", "d3d11va"},
              "-hwaccel_output_format": {"cuda", "nv12", "yuv420p"}, "-f": SOURCE_FORMATS,
              "-fflags": {"+genpts", "+igndts", "+discardcorrupt", "+nobuffer", "+bitexact"}}
    return flag not in limits or value in limits[flag]


def argument_groups(args, *, multiple=False):
    if not isinstance(args, list) or not 1 <= len(args) <= 180:
        raise ValueError("Invalid FFmpeg option list")
    i = 0
    inputs = 0
    while i < len(args):
        flag = args[i]
        if not isinstance(flag, str):
            raise ValueError("Invalid FFmpeg option")
        kind = option_type(flag)
        if kind == "flag" or flag == "-i" or (multiple and flag == OUTPUT):
            inputs += flag == "-i"
            yield (flag,)
            i += 1
            continue
        i += 2
        if i > len(args) or kind is None:
            raise ValueError("Unsupported FFmpeg option")
        value = args[i - 1]
        if not validate_value(flag, kind, value):
            raise ValueError(f"Unsupported FFmpeg value for {flag}")
        yield flag, value
    if not 1 <= inputs <= (MAX_INPUTS if multiple else 1):
        raise ValueError("Unsupported number of FFmpeg inputs")


def job_request(body):
    if not isinstance(body, dict) or set(body) != {"args", "demuxer", "format", "size"}:
        raise ValueError("Invalid FFmpeg job")
    size, source, target = body["size"], body["demuxer"], body["format"]
    if (type(size) is not int or not 0 < size < 2**63 or
            not isinstance(source, str) or source not in DEMUXERS.values() or
            not isinstance(target, str) or target not in FORMATS):
        raise ValueError("Unsupported source or output format")
    return size, source, target, list(argument_groups(body["args"]))


@dataclass(frozen=True)
class Job:
    sources: tuple
    targets: tuple
    groups: tuple
    legacy: bool = False
    probe: str | None = None


def parse_job(body):
    if not isinstance(body, dict) or body.get("version") != 2:
        size, source, target, groups = job_request(body)
        return Job(((source, size),), (target,), (*groups, (OUTPUT,)), legacy=True)
    if set(body) == {"version", "probe"}:
        flag = body["probe"]
        if not isinstance(flag, str) or flag not in PROBES:
            raise ValueError("Unsupported FFmpeg probe")
        return Job((), (), (), probe=flag)
    if set(body) != {"version", "args", "inputs", "outputs"}:
        raise ValueError("Invalid FFmpeg job")
    sources, targets = body["inputs"], body["outputs"]
    if (not isinstance(sources, list) or not 1 <= len(sources) <= MAX_INPUTS or
            not isinstance(targets, list) or not 1 <= len(targets) <= MAX_OUTPUTS or
            any(not isinstance(target, str) or target not in FORMATS for target in targets)):
        raise ValueError("Unsupported FFmpeg inputs or outputs")
    inputs = []
    for item in sources:
        if not isinstance(item, dict) or set(item) != {"format", "size"}:
            raise ValueError("Invalid FFmpeg input")
        fmt, size = item["format"], item["size"]
        if (not isinstance(fmt, str) or fmt not in SOURCE_FORMATS or
                (size is not None and (type(size) is not int or not 0 < size < 2**63))):
            raise ValueError("Unsupported FFmpeg input format or size")
        inputs.append((fmt, size))
    if sum(size is None for _, size in inputs) > 1:
        raise ValueError("Only one input can use stdin")
    groups = tuple(argument_groups(body["args"], multiple=True))
    if (groups[-1] != (OUTPUT,) or groups.count(("-i",)) != len(inputs) or groups.count((OUTPUT,)) != len(targets)
            or any(group[0] == "-f" for group in groups)):
        raise ValueError("Invalid FFmpeg input or output mapping")
    return Job(tuple(inputs), tuple(targets), groups)
