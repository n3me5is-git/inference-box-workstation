import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .ffmpeg_contract import (DEMUXERS, FORMATS, MAX_INPUTS, MAX_OUTPUTS, OUTPUT, PAGE, PATH,
                              PROBES, SOURCE_FORMATS, option_type, parse_job, validate_value)

FILE_FORMATS = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".m4a": "ipod", ".avi": "avi",
                ".mkv": "matroska", ".webm": "webm", ".ts": "mpegts", ".wav": "wav", ".ogg": "ogg",
                ".opus": "ogg", ".mp3": "mp3", ".aac": "adts", ".flac": "flac", ".nut": "nut",
                ".srt": "srt", ".ass": "ass", ".m3u8": "hls", ".mpd": "dash"}
MANDATORY_MUX = {"mp4": "mp4", "mov": "mov", "ipod": "mp4", "wav": "nut", "avi": "nut",
                 "hls": "nut", "dash": "nut", "segment": "nut", "stream_segment": "nut"}
OPTIONAL_MUX = {"matroska", "webm", "mp3", "flac"}
MOV_FLAGS = {"faststart", "frag_keyframe", "empty_moov", "default_base_moof", "separate_moof",
             "dash", "cmaf", "delay_moov", "omit_tfhd_offset", "negative_cts_offsets",
             "use_metadata_tags", "write_colr", "global_sidx", "skip_sidx", "disable_chpl",
             "frag_every_frame", "frag_discont", "skip_trailer"}
LOCAL_MUX_FLAGS = {
    "hls": {"-hls_time", "-hls_list_size", "-hls_flags", "-hls_segment_filename", "-hls_playlist_type",
            "-hls_segment_type", "-start_number", "-hls_fmp4_init_filename", "-hls_base_url"},
    "dash": {"-seg_duration", "-frag_duration", "-use_timeline", "-use_template", "-init_seg_name",
             "-media_seg_name", "-window_size", "-extra_window_size"},
    "segment": {"-segment_time", "-segment_format", "-segment_list", "-segment_list_type",
                "-segment_start_number", "-reset_timestamps", "-segment_times"},
}
LOCAL_MUX_FLAGS["stream_segment"] = LOCAL_MUX_FLAGS["segment"]
ALL_LOCAL_MUX_FLAGS = set().union(*LOCAL_MUX_FLAGS.values())


@dataclass
class Source:
    path: Path | None
    format: str


@dataclass
class Destination:
    path: Path | None
    wire_format: str
    mux_format: str | None
    options: tuple[str, ...]


@dataclass
class Command:
    sources: list[Source]
    destinations: list[Destination]
    args: list[str]
    overwrite: str | None
    probe: str | None = None


def launcher():
    return Path(sys.executable if getattr(sys, "frozen", False) else sys.argv[0]).resolve()


def local_ffmpeg():
    here = launcher()
    options = (os.environ.get("REMOTE_FFMPEG_LOCAL"), here.with_name("ffmpeg-local.exe"), shutil.which("ffmpeg"))
    for candidate in options:
        if candidate:
            path = Path(candidate).resolve()
            if path != here and path.is_file():
                return str(path)
    return None


def connection_options():
    path = launcher().with_name("remote_ffmpeg.json")
    settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    if not isinstance(settings, dict):
        raise ValueError("remote_ffmpeg.json must contain a JSON object")
    address = os.environ.get("REMOTE_FFMPEG_URL", settings.get("url"))
    token = os.environ.get("REMOTE_FFMPEG_TOKEN", settings.get("token"))
    strict = os.environ.get("REMOTE_FFMPEG_REQUIRE_REMOTE")
    if any(value is not None and not isinstance(value, str) for value in (address, token)):
        raise ValueError("FFmpeg URL and token must be strings")
    return address, token, strict == "1" if strict is not None else settings.get("require_remote") is True


def parse_destination(value, fmt, mux_options):
    pipe = value in {"-", "pipe:1"}
    path = None if pipe or fmt == "null" else Path(value)
    target = fmt or (FILE_FORMATS.get(path.suffix.lower()) if path else None)
    if path and (":" in path.name or ("%" in path.name and target not in {"segment", "stream_segment"}) or
                 not path.parent.is_dir()):
        raise ValueError("This FFmpeg output runs locally")
    if not target:
        raise ValueError("Use an explicit format for this FFmpeg output")
    allowed = LOCAL_MUX_FLAGS.get(target, {"-movflags"} if target in {"mp4", "mov", "ipod"} else set())
    if mux_options and (not path or set(mux_options[::2]) - allowed):
        raise ValueError("These muxer options need a compatible local file output")
    if target in MANDATORY_MUX and target != "wav" and pipe:
        raise ValueError("This format requires a seekable output")
    wire = MANDATORY_MUX.get(target, target) if path else target
    if wire not in FORMATS:
        raise ValueError(f"{target} cannot be streamed by the remote worker")
    finalize = target if path and (target in MANDATORY_MUX or target in OPTIONAL_MUX) else None
    return Destination(path, wire, finalize, tuple(mux_options))


def parse_command(argv):
    if not argv or os.environ.get("FFREPORT"):
        raise ValueError("This FFmpeg command runs locally")
    if len(argv) == 1 and argv[0] in PROBES:
        return Command([], [], [], None, argv[0])
    if len(argv) == 2 and argv[0] == "-hide_banner" and argv[1] in PROBES:
        raise ValueError("This FFmpeg probe runs locally with the requested banner settings")

    sources, destinations, args = [], [], []
    overwrite = None
    fmt = None
    mux_options = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg in {"-y", "-n"}:
            overwrite = arg
            continue
        if arg == "-nostdin":
            continue
        kind = option_type(arg)
        if arg in {"-i", "-f", "-movflags"} or arg in ALL_LOCAL_MUX_FLAGS or (kind and kind != "flag"):
            if i >= len(argv):
                raise ValueError(f"Missing argument for {arg}")
            value = argv[i]
            i += 1
            if arg == "-f":
                fmt = value
            elif arg == "-i":
                path = None if value in {"-", "pipe:0"} else Path(value)
                if path is not None and not path.is_file():
                    raise ValueError("This FFmpeg input requires the local process")
                demuxer = fmt or (DEMUXERS.get(path.suffix.lower().lstrip(".")) if path else None)
                if demuxer not in SOURCE_FORMATS:
                    raise ValueError("Use a supported explicit -f before stdin or an unfamiliar extension")
                sources.append(Source(path, demuxer))
                args.append("-i")
                fmt = None
            elif arg == "-movflags":
                flags = re.fullmatch(r"[+-]?[A-Za-z0-9_]+(?:[+-][A-Za-z0-9_]+)*", value)
                if not flags or set(re.split(r"[+-]", value.lstrip("+-"))) - MOV_FLAGS:
                    raise ValueError("This MOV option runs locally")
                mux_options.extend((arg, value))
            elif arg in ALL_LOCAL_MUX_FLAGS:
                mux_options.extend((arg, value))
            elif validate_value(arg, kind, value):
                args.extend((arg, value))
            else:
                raise ValueError(f"Unsupported remote value for {arg}")
        elif kind == "flag":
            args.append(arg)
        elif arg.startswith("-") and arg != "-":
            raise ValueError(f"Unsupported remote option {arg}")
        else:
            destinations.append(parse_destination(arg, fmt, mux_options))
            args.append(OUTPUT)
            fmt, mux_options = None, []

    if not 1 <= len(sources) <= MAX_INPUTS or not 1 <= len(destinations) <= MAX_OUTPUTS:
        raise ValueError("The bridge supports up to four inputs and four outputs")
    if args[-1] != OUTPUT or fmt or mux_options:
        raise ValueError("FFmpeg options remain after the final output")
    if sum(source.path is None for source in sources) > 1:
        raise ValueError("At most one FFmpeg input can read stdin")
    piping = sum(item.path is None and item.wire_format != "null" for item in destinations)
    progress_stdout = "-progress" in args and args[args.index("-progress") + 1] == "pipe:1"
    if piping > 1 or (piping and progress_stdout):
        raise ValueError("Overlapping use of stdout runs locally")
    source_paths = {source.path.resolve() for source in sources if source.path is not None}
    for target in destinations:
        if target.path is None:
            continue
        physical = target.path.resolve()
        if physical in source_paths or (target.path.exists() and overwrite != "-y"):
            raise ValueError("The local FFmpeg process handles this destination")
        source_paths.add(physical)
    return Command(sources, destinations, args, overwrite)


def websocket_url(value):
    url = urlsplit(value)
    schemes = {"https": "wss", "http": "ws", "wss": "wss", "ws": "ws"}
    if (url.scheme not in schemes or not url.netloc or url.username is not None or
            url.query or url.fragment or url.path.rstrip("/") not in {"", "/v1", PATH}):
        raise ValueError("Set REMOTE_FFMPEG_URL to the Inference Box API host")
    return urlunsplit((schemes[url.scheme], url.netloc, PATH, "", ""))


def relay(socket, inputs, outputs, sizes):
    while True:
        event = socket.recv(timeout=180)
        if isinstance(event, bytes):
            if event[:1] == b"O" and len(event) >= 2 and event[1] < len(outputs):
                target, chunk = outputs[event[1]], event[2:]
            elif event[:1] in {b"E", b"P"}:
                target = sys.stderr.buffer if event[:1] == b"E" else sys.stdout.buffer
                chunk = event[1:]
            else:
                raise ValueError("Unknown FFmpeg output channel")
            target.write(chunk)
            target.flush()
            continue
        control = json.loads(event)
        op = control.get("op")
        if op == "read":
            index, offset, length = control.get("source"), control.get("offset"), control.get("length")
            if type(index) is not int or not 0 <= index < len(inputs) or type(length) is not int or not 0 < length <= PAGE:
                raise ValueError("Invalid input requested by the worker")
            source, size = inputs[index], sizes[index]
            if size is None and offset is None:
                socket.send(source.read1(length))
                continue
            if type(offset) is not int or size is None or not 0 <= offset < size or offset + length > size:
                raise ValueError("Invalid input range requested by the worker")
            source.seek(offset)
            data = source.read(length)
            if len(data) != length:
                raise ValueError("Input file changed during transcoding")
            socket.send(data)
        elif op == "exit":
            return int(control["code"])
        elif op == "error":
            raise ValueError(control["message"])
        else:
            raise ValueError("Unknown FFmpeg bridge message")


@contextmanager
def local_muxer(executable, destination, overwrite):
    output = str(destination.path.resolve())
    muxer = subprocess.Popen([executable, "-hide_banner", "-loglevel", "error", "-nostdin",
                              overwrite or "-n", "-f", destination.wire_format, "-i", "pipe:0",
                              "-map", "0", "-c", "copy", *destination.options,
                              "-f", destination.mux_format, output], stdin=subprocess.PIPE)
    try:
        yield muxer
    finally:
        if not muxer.stdin.closed:
            muxer.stdin.close()
        if muxer.poll() is None:
            muxer.terminate()
            muxer.wait()


def run_remote(url, token, parsed, executable, mark_started):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with ExitStack() as stack:
        inputs, sizes = [], []
        for source in parsed.sources:
            if source.path is None:
                inputs.append(sys.stdin.buffer)
                sizes.append(None)
            else:
                file = stack.enter_context(source.path.open("rb"))
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("The bridge requires a regular input file")
                inputs.append(file)
                sizes.append(info.st_size)
        payload = {"version": 2, "probe": parsed.probe} if parsed.probe else {
            "version": 2, "args": parsed.args,
            "inputs": [{"format": source.format, "size": size} for source, size in zip(parsed.sources, sizes)],
            "outputs": [destination.wire_format for destination in parsed.destinations],
        }
        parse_job(payload)
        socket = stack.enter_context(connect(url, additional_headers=headers, max_size=PAGE + 1,
                                             max_queue=4, compression=None, proxy=None,
                                             open_timeout=8, close_timeout=2))
        socket.send(json.dumps(payload))
        accepted = json.loads(socket.recv(timeout=20))
        if accepted.get("op") != "started":
            raise ValueError(accepted.get("message", "The worker did not start FFmpeg"))
        mark_started()
        outputs, muxers = [], []
        for target in parsed.destinations:
            if target.path is None:
                outputs.append(sys.stdout.buffer)
            elif target.mux_format and executable:
                muxer = stack.enter_context(local_muxer(executable, target, parsed.overwrite))
                muxers.append(muxer)
                outputs.append(muxer.stdin)
            else:
                outputs.append(stack.enter_context(target.path.open("wb" if parsed.overwrite == "-y" else "xb")))
        code = relay(socket, inputs, outputs, sizes)
        for muxer in muxers:
            muxer.stdin.close()
        for muxer in muxers:
            result = muxer.wait()
            if not code:
                code = result
        return code


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    local = local_ffmpeg()
    remote_only = os.environ.get("REMOTE_FFMPEG_REQUIRE_REMOTE") == "1"
    trace = os.environ.get("REMOTE_FFMPEG_TRACE") == "1"
    started = False

    def mark_started():
        nonlocal started
        started = True
        if trace:
            print("remote_ffmpeg: running on the remote worker", file=sys.stderr)

    try:
        address, token, remote_only = connection_options()
        if not address:
            raise ValueError("Missing REMOTE_FFMPEG_URL")
        parsed = parse_command(argv)
        if not local and any(target.mux_format in MANDATORY_MUX for target in parsed.destinations):
            raise ValueError("This output requires ffmpeg-local.exe to finalize the container")
        return run_remote(websocket_url(address), token, parsed, local, mark_started)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, WebSocketException, TimeoutError) as exc:
        if local and not remote_only and not started:
            if trace:
                print(f"remote_ffmpeg: running locally ({exc})", file=sys.stderr)
            return subprocess.call([local, *argv])
        print(f"remote_ffmpeg: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
