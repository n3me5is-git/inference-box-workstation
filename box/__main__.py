import argparse
import asyncio
import logging
import os
import signal
import sys
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path

import truststore

from .config import Configuration
from .service import Runtime


@contextmanager
def instance_lock(state):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "instance.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("Inference Box is already running") from exc
        yield


async def serve(config, boot_event=None):
    runtime = Runtime(config, tray_token=os.environ.pop("INFERENCE_BOX_TRAY_KEY", None))
    for signum in (signal.SIGINT, signal.SIGTERM):
        with suppress(ValueError):
            signal.signal(signum, lambda *_: runtime.stop.set())
    if boot_event is None:
        await runtime.serve()
        return
    from .windows_boot import wait_for_stop

    watch = asyncio.create_task(wait_for_stop(boot_event, runtime.stop))
    try:
        await runtime.serve()
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)


def main():
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    # Keep Fetch's connection pinning on the direct transport, including redirects.
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    truststore.inject_into_ssl()
    parser = argparse.ArgumentParser(description="Inference Box")
    default_home = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()
    parser.add_argument("--home", type=Path, default=default_home)
    parser.add_argument("--root", type=Path, help="Directory holding Models and Engines")
    parser.add_argument("--profiles", type=Path)
    parser.add_argument("--serve", action="store_true", help="Run the API without the desktop tray")
    if os.name == "nt":
        parser.add_argument("--boot-server", action="store_true", help="Run from the Windows boot task")
        parser.add_argument("--configure-boot", choices=("enable", "disable"), help=argparse.SUPPRESS)
        parser.add_argument("--boot-owner", help=argparse.SUPPRESS)
    parser.add_argument("--start-minimized", action="store_true", help="Start the desktop app in the notification area")
    parser.add_argument("--check-config", action="store_true", help="Validate configuration and exit")
    args = parser.parse_args()
    if os.name == "nt" and args.configure_boot:
        from . import windows_boot

        try:
            config = Configuration(args.home, args.root, args.profiles)
            command = ["--boot-server", "--boot-owner", args.boot_owner, "--home", str(config.base),
                       "--root", str(config.root), "--profiles", str(config.profile_path.resolve())]
            guard = instance_lock(config.state) if args.configure_boot == "enable" else nullcontext()
            with guard:
                windows_boot.configure(config.base, config.root, config.profile_path, args.configure_boot,
                                       args.boot_owner, command)
        except (Exception, SystemExit) as exc:
            windows_boot.show_configuration_error(exc)
            raise SystemExit(1) from exc
        return
    config = Configuration(args.home, args.root, args.profiles)
    if args.check_config:
        from .admin import PLAYGROUND_UI, PUBLIC
        pages = [PUBLIC / "index.html", *(PLAYGROUND_UI / name for name in (
            "index.html", "playground.css", "playground.js", "help.js", "help.css", "media-controls.js",
        ))]
        if not all(page.is_file() for page in pages) or not config.profiles:
            raise SystemExit("Packaged UI or model profiles are missing")
        return
    if os.name == "nt" and args.boot_server:
        from .windows_boot import stop_event

        with instance_lock(config.state), stop_event(config.base, args.boot_owner) as event:
            asyncio.run(serve(config, event))
    elif args.serve or os.name != "nt":
        with instance_lock(config.state):
            asyncio.run(serve(config))
    else:
        from .tray import desktop
        desktop(config, minimized=args.start_minimized)


if __name__ == "__main__":
    main()
