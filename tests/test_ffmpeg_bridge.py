import asyncio

import httpx
import pytest

from box.ffmpeg_bridge import RangeSource
from box.ffmpeg_contract import OUTPUT, PAGE, job_request, parse_job
from box.remote_ffmpeg import parse_command, websocket_url


def test_remote_cli_selects_seekable_mp4_and_preserves_args(tmp_path):
    source = tmp_path / "input clip.mp4"
    source.touch()
    dest = tmp_path / "output clip.mp4"
    args = ["-y", "-ss", "00:00:30.5", "-i", str(source), "-t", "5", "-c:v",
            "h264_nvenc", "-progress", "pipe:1", "-movflags", "+faststart", str(dest)]
    command = parse_command(args)
    assert command.sources[0].path == source and command.destinations[0].path == dest
    assert command.destinations[0].options == ("-movflags", "+faststart")
    assert command.destinations[0].mux_format == "mp4"
    assert command.args == ["-ss", "00:00:30.5", "-i", "-t", "5", "-c:v", "h264_nvenc",
                            "-progress", "pipe:1", OUTPUT]
    assert websocket_url("https://workstation.example/v1") == "wss://workstation.example/v1/ffmpeg"
    for options in (["-vf", "movie=C:/temp/1.mp4"], ["-progress", "C:/log.txt"], ["-report"]):
        with pytest.raises(ValueError):
            parse_command(["-i", str(source), *options, str(dest)])


def test_ffmpeg_routing_supports_file_and_stdin_filters_and_multiple_outputs(tmp_path):
    source = tmp_path / "source.mp4"
    source.touch()
    command = parse_command(["-i", str(source), "-f", "wav", "-i", "pipe:0",
                             "-filter_complex", "[0:v]scale=320:240[v];[1:a]volume=0.5[a]",
                             "-map", "[v]", "-map", "[a]", "-c:v", "h264_nvenc", str(tmp_path / "result.mov"),
                             "-map", "1:a", "-c:a", "pcm_s16le", str(tmp_path / "audio.wav")])
    assert [item.path for item in command.sources] == [source, None]
    assert [(target.wire_format, target.mux_format) for target in command.destinations] == [
        ("mov", "mov"), ("nut", "wav"),
    ]
    job = parse_job({"version": 2, "args": command.args, "outputs": ["mov", "nut"],
                     "inputs": [{"format": "mov", "size": 20}, {"format": "wav", "size": None}]})
    assert job.sources == (("mov", 20), ("wav", None))
    assert job_request({"args": ["-i", "-an"], "size": 20, "format": "mp4", "demuxer": "mov"})[0] == 20
    for graph in ("scale=320:240,movie=file.mp4", "[0:v]scale=320:240;amovie=test.wav",
                  "subtitles=captions.ass", r"scale=320:240\;movie=test.mp4"):
        with pytest.raises(ValueError):
            parse_command(["-i", str(source), "-vf", graph, str(tmp_path / "result.mkv")])


def test_range_seek_reuses_page_and_preserves_bytes():
    async def run():
        length = 3 * PAGE + 57
        data = (bytes(range(251)) * (length // 251 + 1))[:length]
        requested = []

        async def read(offset, length):
            requested.append(offset)
            return data[offset:offset + length]

        source = RangeSource(len(data), read)
        listener = await asyncio.start_server(source.serve, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}{source.path}"
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                tail = await client.get(url, headers={"Range": "bytes=-23"})
                head = await client.get(url, headers={"Range": "bytes=17-34"})
                repeated = await client.get(url, headers={"Range": "bytes=-23"})
                bad = await client.get(url, headers={"Range": f"bytes={len(data)}-"})
            assert tail.status_code == head.status_code == repeated.status_code == 206
            assert bad.status_code == 416
            assert tail.content == repeated.content == data[-23:]
            assert head.content == data[17:35]
            assert requested == [3 * PAGE, 0]
        finally:
            listener.close()
            await source.close()
            await listener.wait_closed()

    asyncio.run(run())
