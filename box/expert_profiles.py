import base64
import binascii
import json
import re
import struct
import time
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import Response

from .config import atomic_json

PATH = "/v1/expert-profiles"
IDENTIFIER = re.compile(r"[0-9a-f]{32}")
MAX_BYTES = 100_000


def supported(profile):
    return bool(profile and profile.id.startswith("qwen4-") and profile.uses_strata and
                "--expert-profile" in (profile.engine_config or {}).get("args", []))


def resolve(config, model):
    profile, _ = config.resolve(model)
    if not supported(profile):
        raise HTTPException(404, "This model has no Strata expert profiles")
    return profile


def check_ranking(binary):
    if not 24 <= len(binary) <= MAX_BYTES:
        raise HTTPException(400, "Invalid STRP file size")
    magic, version, layers, experts, slots, count = struct.unpack_from("<4s5I", binary)
    if (magic, version, layers, experts) != (b"STRP", 1, 40, 256) or not 1 <= count <= slots <= 10240:
        raise HTTPException(400, "Expected a Strata version 1 ranking for a 40 × 256 Qwen4 model")
    if len(binary) not in {24 + count * 4, 24 + count * 8}:
        raise HTTPException(400, "Truncated STRP ranking")
    pairs = list(struct.iter_unpack("<HH", binary[24:24 + count * 4]))
    if len(set(pairs)) != count or any(layer >= layers or expert >= experts for layer, expert in pairs):
        raise HTTPException(400, "Invalid STRP expert positions")


class ExpertProfiles:
    def __init__(self, state):
        self.root = state / "expert-profiles"
        self.session = self.root / "live" / uuid4().hex
        self.override = {}

    def directory(self, model):
        return self.root / "saved" / model

    def metadata(self, model):
        path = self.directory(model) / "index.json"
        if not path.exists():
            return {"profiles": {}, "default": None, "capture": False}
        return json.loads(path.read_text(encoding="utf-8"))

    def current(self, profile):
        if not supported(profile):
            return None, False
        info = self.metadata(profile.id)
        name = self.override.get(profile.id, info["default"])
        return name, info["capture"]

    def configure(self, profile, configuration, selected, snapshot):
        if selected:
            args = configuration["args"]
            args[args.index("--expert-profile") + 1] = str(self.directory(profile.id) / f"{selected}.strp")
        if snapshot:
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            configuration["expert_profile_save"] = str(snapshot)
            configuration["expert_profile_save_every"] = 0.1

    def snapshot_path(self):
        return self.session / (uuid4().hex + ".strp")

    @staticmethod
    def loaded(scheduler, model):
        return next((worker for worker in scheduler.gpu_workers() if worker.profile.id == model
                     and worker.process.returncode is None), None)

    def status(self, profile, scheduler):
        model = profile.id
        info = self.metadata(model)
        worker = self.loaded(scheduler, model)
        snapshot_at = None
        if worker and worker.expert_snapshot:
            try:
                snapshot_at = worker.expert_snapshot.stat().st_mtime
            except FileNotFoundError:
                pass
        return {"model": model, "profiles": list(info["profiles"].values()), "default": info["default"],
                "selected": self.current(profile)[0], "capture": info["capture"], "loaded": worker is not None,
                "active": worker.expert_options[0] if worker else None, "snapshot_at": snapshot_at}

    def export(self, model, identifier):
        item = self.metadata(model)["profiles"].get(identifier) if IDENTIFIER.fullmatch(identifier) else None
        if not item:
            raise HTTPException(404, "Expert profile unavailable")
        binary = (self.directory(model) / f"{identifier}.strp").read_bytes()
        return Response(binary, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{identifier}.strp"', "Cache-Control": "no-store",
        })

    def change(self, profile, scheduler, body):
        model = profile.id
        folder = self.directory(model)
        info = self.metadata(model)
        action, identifier = body.get("action"), body.get("id")
        entries = info["profiles"]
        if action in ("use", "default", "remove", "rename"):
            if not (identifier is None and action in ("use", "default")) and (
                    not isinstance(identifier, str) or identifier not in entries):
                raise HTTPException(404, "Expert profile unavailable")
        if action in ("save", "import", "rename"):
            name = body.get("name")
            if not isinstance(name, str) or not (name := name.strip()) or len(name) > 80:
                raise HTTPException(400, "Provide a profile name of up to 80 characters")
            if any(row["name"].casefold() == name.casefold() for key, row in entries.items() if key != identifier):
                raise HTTPException(409, "Expert profile name already exists")
        if action in ("save", "import"):
            if action == "save":
                worker = self.loaded(scheduler, model)
                try:
                    if not worker or not worker.expert_snapshot:
                        raise FileNotFoundError
                    binary = worker.expert_snapshot.read_bytes()
                except FileNotFoundError as exc:
                    raise HTTPException(409, "No live snapshot yet. Enable capture, then run more requests.") from exc
            else:
                try:
                    binary = base64.b64decode(body.get("strp_base64", ""), validate=True)
                except (ValueError, TypeError, binascii.Error) as exc:
                    raise HTTPException(400, "Provide a base64-encoded STRP file") from exc
            check_ranking(binary)
            identifier = uuid4().hex
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{identifier}.strp").write_bytes(binary)
            entries[identifier] = {"id": identifier, "name": name, "created_at": time.time()}
        elif action == "rename":
            entries[identifier]["name"] = name
        elif action == "default":
            info["default"] = identifier
            self.override.pop(model, None)
        elif action == "use":
            self.override[model] = identifier
            return self.status(profile, scheduler)
        elif action == "remove":
            del entries[identifier]
            if info["default"] == identifier:
                info["default"] = None
            if self.override.get(model) == identifier:
                self.override.pop(model)
        elif action == "capture":
            if type(body.get("enabled")) is not bool:
                raise HTTPException(400, "enabled must be a boolean")
            info["capture"] = body["enabled"]
        else:
            raise HTTPException(400, "Unknown expert profile operation")
        atomic_json(folder / "index.json", info)
        if action == "remove":
            (folder / f"{identifier}.strp").unlink(missing_ok=True)
        return self.status(profile, scheduler)
