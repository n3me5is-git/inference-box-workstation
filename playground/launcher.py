import argparse
import json
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ORIGIN = "http://127.0.0.1:8783"
APP = b'{"app":"inference-box-playground"}'
LIMIT = 48 * 2**20
AUDIO_UPLOAD_ROUTES = {
    "/v1/audio/transcriptions", "/v1/audio/diarizations", "/v1/audio/alignments",
}
ROUTES = {
    "/v1/catalog": {"GET"},
    "/v1/chat/completions": {"POST"},
    "/v1/embeddings": {"POST"},
    **dict.fromkeys(AUDIO_UPLOAD_ROUTES, {"POST"}),
    "/v1/audio/speech": {"POST"},
    "/v1/native/inference": {"POST"},
    "/image/queue": {"POST"},
    "/audio/queue": {"POST"},
    "/v1/search": {"POST"},
    "/mcp/fetch": {"POST"},
    "/v1/ffmpeg/uploads": {"GET", "POST"},
    "/v1/ffmpeg/jobs": {"POST"},
}
JOB_ROUTE = re.compile(r"/v1/(jobs|artifacts)/[0-9a-f]{32}")
STATUS_ROUTE = re.compile(r"/v1/requests/[a-f0-9]{32}")
NATIVE_MODEL = re.compile(r"/v1/native/models/[a-z0-9][a-z0-9._-]{0,62}")
VOICE_LIST = re.compile(r"/v1/audio/voices\?model=[a-z0-9][a-z0-9._-]{0,69}")
FFMPEG_UPLOAD = re.compile(r"/v1/ffmpeg/uploads/[0-9a-f]{32}")
FFMPEG_CHUNK = re.compile(r"/v1/ffmpeg/uploads/[0-9a-f]{32}\?offset=[0-9]{1,11}")
FFMPEG_JOB = re.compile(r"/v1/ffmpeg/jobs/[0-9a-f]{32}")
FFMPEG_ASSET = re.compile(r"/v1/ffmpeg/jobs/[0-9a-f]{32}/assets/[1-4]")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/playground.css": ("playground.css", "text/css; charset=utf-8"),
    "/playground.js": ("playground.js", "text/javascript; charset=utf-8"),
    "/help.js": ("help.js", "text/javascript; charset=utf-8"),
    "/media-controls.js": ("media-controls.js", "text/javascript; charset=utf-8"),
    "/help.css": ("help.css", "text/css; charset=utf-8"),
    "/markdown-it.js": ("markdown-it.js", "text/javascript; charset=utf-8"),
    "/markdown-it.LICENSE.txt": ("markdown-it.LICENSE.txt", "text/plain; charset=utf-8"),
}
STATIC = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))


def allows(route, method):
    if FFMPEG_CHUNK.fullmatch(route):
        return method == "PUT"
    if FFMPEG_UPLOAD.fullmatch(route) or FFMPEG_JOB.fullmatch(route):
        return method in {"GET", "DELETE"}
    if FFMPEG_ASSET.fullmatch(route):
        return method == "GET"
    allowed = ROUTES.get(route)
    if not allowed:
        job = JOB_ROUTE.fullmatch(route)
        if job:
            allowed = {"GET", "DELETE"} if job.group(1) == "jobs" else {"GET"}
        elif STATUS_ROUTE.fullmatch(route) or NATIVE_MODEL.fullmatch(route) or VOICE_LIST.fullmatch(route):
            allowed = {"GET"}
    return bool(allowed and method in allowed)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, content=b"", mime="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; "
                         "img-src 'self' data: blob:; media-src blob:; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.headers.get("Host") != "127.0.0.1:8783":
            return self.reply(403)
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.reply(200, APP, "application/json")
        if path not in FILES:
            return self.reply(404)
        name, mime = FILES[path]
        self.reply(200, (STATIC / name).read_bytes(), mime)

    def do_POST(self):
        if self.headers.get("Host") != "127.0.0.1:8783" or self.headers.get("Origin") != ORIGIN:
            return self.reply(403)
        if self.path == "/session/quit" and self.headers.get("X-Playground-Action") == "quit":
            self.reply(204)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if not self.path.startswith("/bridge/"):
            return self.reply(404)
        route = self.path[len("/bridge"):]
        method = self.headers.get("X-Playground-Method")
        if not allows(route, method):
            return self.reply(405)
        self.forward(method, route)

    def forward(self, method, route):
        try:
            target = urllib.parse.urlsplit(self.headers.get("X-Playground-Target", ""))
            if (target.scheme not in {"http", "https"} or not target.hostname or target.username is not None
                    or target.path or target.query or target.fragment or target.port == 8783):
                raise ValueError("Origine API non valida")
            length = int(self.headers.get("Content-Length", "0"))
            audio_upload = route in AUDIO_UPLOAD_ROUTES
            if not 0 <= length <= (1024 * 2**20 if audio_upload else LIMIT):
                raise ValueError("Richiesta troppo grande")
            headers = {name: self.headers[name] for name in ("Authorization", "Content-Type", "X-Inference-Request-ID") if name in self.headers}
            if audio_upload and length:
                headers["Content-Length"] = str(length)
                payload = self.upload_chunks(length)
            else:
                payload = self.rfile.read(length) if length else None
            request = urllib.request.Request(target.geturl() + route, data=payload, headers=headers, method=method)
        except ValueError as exc:
            return self.error(400, str(exc))
        try:
            try:
                upstream = DIRECT.open(request, timeout=600)
            except urllib.error.HTTPError as error:
                if 300 <= error.code < 400:
                    error.close()
                    return self.error(502, "L’endpoint ha reindirizzato la richiesta. Usa l’indirizzo finale.")
                upstream = error
            with upstream as response:
                if response.code == 200 and FFMPEG_ASSET.fullmatch(route):
                    return self.stream_asset(response)
                data = response.read(128 * 2**20 + 1)
                if len(data) > 128 * 2**20:
                    return self.error(502, "Risposta dell’endpoint troppo grande.")
                self.reply(response.code, data, response.headers.get("Content-Type", "application/octet-stream"))
        except (OSError, ValueError):
            return self.error(502, "Il Playground non riesce a raggiungere l’endpoint API.")

    def upload_chunks(self, remaining):
        while remaining:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                raise OSError("Upload interrotto")
            remaining -= len(chunk)
            yield chunk

    def stream_asset(self, response):
        self.send_response(200)
        for header in ("Content-Type", "Content-Length", "Content-Disposition"):
            if response.headers.get(header):
                self.send_header(header, response.headers[header])
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while chunk := response.read(64 * 1024):
                self.wfile.write(chunk)
        except OSError:
            self.close_connection = True

    def error(self, code, message):
        self.reply(code, json.dumps({"error": {"message": message}}).encode(), "application/json")


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    parser = argparse.ArgumentParser(description="Inference Box Playground")
    parser.add_argument("--base-url", help="Preselect an Inference Box API endpoint")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not all((STATIC / name).is_file() for name, _ in FILES.values()):
        raise SystemExit("Packaged playground files are missing")
    if args.check:
        return
    address = ORIGIN + ("/?" + urllib.parse.urlencode({"api": args.base_url}) if args.base_url else "/")
    try:
        server = Server(("127.0.0.1", 8783), Handler)
    except OSError:
        try:
            with urllib.request.urlopen(ORIGIN + "/health", timeout=2) as reply:
                running = json.load(reply) == json.loads(APP)
        except (OSError, ValueError):
            running = False
        if not running:
            raise SystemExit("Port 8783 is already in use")
        if not args.no_browser:
            webbrowser.open(address)
        return
    with server:
        tray = None
        try:
            if os.name == "nt" and not args.no_tray:
                tray = start_tray(address, server)
            if not args.no_browser:
                threading.Thread(target=webbrowser.open, args=(address,), daemon=True).start()
            server.serve_forever()
        finally:
            if tray:
                tray.stop()


def start_tray(address, server):
    import pystray
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 59, 59), 13, fill="#182e56")
    draw.polygon(((25, 16), (25, 48), (48, 32)), fill="#a9c8ff")
    tray = pystray.Icon("InferenceBoxPlayground", image, "Inference Box Playground", pystray.Menu(
        pystray.MenuItem("Apri Playground", lambda *_: webbrowser.open(address), default=True),
        pystray.MenuItem("Esci dal Playground", lambda *_: server.shutdown()),
    ))
    tray.run_detached()
    return tray


if __name__ == "__main__":
    main()
