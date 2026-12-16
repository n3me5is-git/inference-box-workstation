import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

PACKAGE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).parent.parent))
MODES = {"cpu", "gpu"}
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Settings(StrictModel):
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8780, ge=1024, le=65535)
    admin_host: str = "127.0.0.1"
    admin_port: int = Field(default=8781, ge=1024, le=65535)
    tunnel_port: int = Field(default=8782, ge=1024, le=65535)
    auth_required: bool = True
    lan_bypass: bool = True
    lan_empty_bearer: bool = True
    catalog_capabilities: bool = True
    catalog_llm_embeddings_only: bool = False
    idle_seconds: int = Field(default=90, ge=0, le=3600)
    gpu_resident_limit: int = Field(default=2, ge=1, le=4)
    gpu_reserve_mib: int = Field(default=512, ge=128, le=8192)
    ram_reserve_mib: int = Field(default=1024, ge=256, le=32768)
    artifact_ttl_seconds: int = Field(default=300, ge=5, le=86400)
    queue_limit: int = Field(default=32, ge=1, le=1000)
    request_limit_mib: int = Field(default=32, ge=1, le=256)
    stt_request_limit_mib: int = Field(default=512, ge=1, le=1024)
    request_logging: bool = False
    statistics: bool = False
    log_retention_days: int = Field(default=0, ge=0, le=90)
    statistics_retention_days: int = Field(default=0, ge=0, le=90)
    prefix_cache: bool = False
    search_enabled: bool = True
    chat_web_search: Literal["auto", "always", "off"] = "auto"
    search_backend: Literal["auto", "duckduckgo", "mojeek"] = "auto"
    search_attempts: int = Field(default=2, ge=1, le=3)
    web_context_max_bytes: int = Field(default=4096, ge=256, le=65536)
    web_result_max_bytes: int = Field(default=8192, ge=256, le=65536)
    compaction_trim_enabled: bool = True
    compaction_chunk_enabled: bool = True
    compaction_tool_output_bytes: int = Field(default=4096, ge=0, le=65536)
    compaction_wider_enabled: bool = False
    compaction_wider_profile: str = ""
    chat_wider_on_context_overflow: bool = False
    compaction_retry_order: Literal["trim", "wider", "blocks"] = "trim"
    playground_origins: list[str] = ["http://127.0.0.1:8783", "http://localhost:8783"]
    prisma_playground: bool = False
    cloudflared: str = "cloudflared"
    ffmpeg_bridge: bool = False
    ffmpeg_binary: str = ""
    ffmpeg_file_jobs: bool = True
    ffmpeg_lan_upload_mb: int = Field(default=5000, ge=1, le=50000)
    ffmpeg_remote_upload_mb: int = Field(default=300, ge=1, le=50000)
    pause_processes: list[str] = []
    pause_steam_gpu: bool = False
    model_overrides: dict[str, dict[str, int | bool]] = {}
    model_aliases: dict[str, str] = {
        "chat": "bonsai-24k", "chat-fast": "bonsai-9b", "chat-long": "qwen4-unsloth",
        "vision": "gemma-e4b", "embeddings": "embeddinggemma-2",
    }
    custom_model: str = "qwen4-unsloth"
    custom_context: int = Field(default=32768, ge=2048, le=262144)

    @model_validator(mode="after")
    def check_listeners(self):
        if any(host not in {"127.0.0.1", "0.0.0.0"} for host in (self.api_host, self.admin_host)):
            raise ValueError("Listeners accept 127.0.0.1 or 0.0.0.0")
        if len({self.api_port, self.admin_port, self.tunnel_port}) != 3:
            raise ValueError("The API, settings and tunnel need separate ports")
        for origin in self.playground_origins:
            parsed = urlsplit(origin)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                    or parsed.path or parsed.query or parsed.fragment or "*" in origin):
                raise ValueError("Playground origins must be explicit HTTP(S) origins without a path")
        return self


class ContextVariant(StrictModel):
    id: str
    title: str = ""
    context: int = Field(ge=2048, le=262144)
    enabled: bool = True
    command: list[str] | None = None
    legacy: bool = False
    priority: int | None = Field(default=None, ge=-100, le=100)


class GPUMemory(StrictModel):
    vram_mib: int = Field(ge=1)
    ram_mib: int = Field(ge=1)
    max_context: int | None = Field(default=None, ge=2048, le=262144)


class ImageLimits(StrictModel):
    min_dimension: int = Field(default=256, ge=64, le=4096)
    max_dimension: int = Field(default=1024, ge=64, le=4096)
    max_pixels: int = Field(default=786432, ge=4096, le=4096**2)
    dimension_step: int = Field(default=64, ge=1, le=256)
    default_size: tuple[int, int] = (512, 768)
    edit_modes: list[Literal["img2img", "mask", "reference"]] = ["img2img", "mask"]

    def accepts(self, width, height):
        return (all(self.min_dimension <= side <= self.max_dimension and not side % self.dimension_step
                    for side in (width, height)) and width * height <= self.max_pixels)

    @model_validator(mode="after")
    def check_default(self):
        if not self.accepts(*self.default_size) or ("mask" in self.edit_modes and "img2img" not in self.edit_modes):
            raise ValueError("Invalid image defaults or edit modes")
        return self


class ImagePreset(StrictModel):
    steps: int = Field(ge=1, le=150)
    cfg_scale: float = Field(ge=0, le=30)
    sampling_method: str
    scheduler: str
    negative_prompt: str | None = None
    lora: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]+$")


class Profile(StrictModel):
    id: str
    title: str
    kind: str
    adapter: str = "http"
    enabled: bool = True
    priority: int = Field(default=10, ge=-100, le=100)
    modes: list[str] = ["gpu"]
    command: list[str] = []
    mode_args: dict[str, list[str]] = {}
    assets: list[str] = []
    env: dict[str, str] = {}
    engine_config: dict | None = None
    cwd: str | None = None
    health: str = "/health"
    upstream_model: str | None = None
    endpoint: str | None = None
    startup_seconds: int = Field(default=150, ge=1, le=900)
    timeout_seconds: int = Field(default=900, ge=1, le=7200)
    context: int | None = Field(default=None, ge=1, le=262144)
    max_context: int | None = Field(default=None, ge=2048, le=262144)
    context_presets: list[int] = []
    context_variants: list[ContextVariant] = []
    gpu_memory: GPUMemory | None = None
    reasoning: bool = False
    tool_use: bool = False
    image_limits: ImageLimits | None = None
    image_presets: dict[str, ImagePreset] = {}
    default_image_preset: str | None = None
    embedding_modalities: list[Literal["text", "image", "audio", "video"]] = ["text"]
    embedding_dimensions: int | None = Field(default=None, ge=1)
    embedding_min_dimensions: int | None = Field(default=None, ge=1)
    embedding_revision: str | None = None
    audio_operation: Literal["split-music", "split-speakers", "denoise"] | None = None
    details: str | None = None

    @property
    def uses_strata(self):
        return any(flag == "--engine" and name == "strata"
                   for flag, name in zip(self.command, self.command[1:]))

    @model_validator(mode="after")
    def check_modes(self):
        if not NAME.fullmatch(self.id) or not self.modes or set(self.modes) - MODES:
            raise ValueError("Invalid profile id or modes")
        if not self.command:
            raise ValueError("An engine command is required")
        if self.embedding_min_dimensions is not None and (
                self.kind != "embeddings" or self.embedding_min_dimensions > (self.embedding_dimensions or 0)):
            raise ValueError("Embedding truncation requires a native dimension at least as large as the minimum")
        if self.adapter not in {"http", "image-cli", "tts-cli", "music", "audio-cli", "whisperx"}:
            raise ValueError("Unknown adapter")
        if self.adapter == "whisperx" and self.kind != "stt":
            raise ValueError("WhisperX profiles must be speech transcription models")
        if ((self.kind == "audio-separation") != (self.adapter == "audio-cli") or
                (self.kind == "audio-separation") != (self.audio_operation is not None)):
            raise ValueError("Audio separation profiles need an audio-cli adapter and audio operation")
        if self.image_presets or self.default_image_preset is not None:
            if (self.kind != "image" or self.adapter != "image-cli" or
                    self.default_image_preset not in self.image_presets or
                    any(not NAME.fullmatch(name) for name in self.image_presets)):
                raise ValueError("Image presets need a valid default on an image CLI profile")
            if any(preset.lora for preset in self.image_presets.values()) and "--lora-model-dir" not in self.command:
                raise ValueError("Image LoRAs require a configured model directory")
        if self.context is not None and (self.max_context or self.context) < self.context:
            raise ValueError("The context limit must include the model's default context")
        for size in self.context_presets:
            if (self.kind != "llm" or size % 1024
                    or not 2048 <= size <= (self.max_context or self.context or 0)):
                raise ValueError("Context preset needs an LLM and a size within its configured limit")
        for variant in self.context_variants:
            if (not NAME.fullmatch(variant.id) or variant.id == "custom" or variant.id.endswith("-custom")
                    or self.kind != "llm" or variant.context > (self.max_context or self.context or 0)):
                raise ValueError("A virtual context needs a unique model ID and a size within the LLM limit")
            if variant.command is not None:
                self.check_command(variant.command, context=True)
        if self.kind == "llm" and self.context is not None:
            self.check_command(self.command, context=True)
        return self

    def check_command(self, command, *, context=False):
        if not command or command[0] != self.command[0] or any(not item or "\0" in item for item in command):
            raise ValueError("Keep the installed engine executable and provide one nonempty argument per line")
        if "--alias" in command and (command.count("--alias") != 1 or command[-1] == "--alias"):
            raise ValueError("The engine alias flag needs one value")
        if context:
            args, flag = self.context_arguments(command)
            if (args.count(flag) != 1 or args[-1] == flag or not args[args.index(flag) + 1].isdigit() or
                    any(arg == "-c" or arg.startswith(flag + "=") for arg in args)):
                raise ValueError(f"The engine needs one '{flag}' followed by its numeric value")

    def context_arguments(self, command):
        args = (self.engine_config or {}).get("args")
        if isinstance(args, list) and all(isinstance(arg, str) for arg in args) and "--max-context" in args:
            return args, "--max-context"
        return command, "--ctx-size"

    def fixed_contexts(self):
        return [*(ContextVariant(id=f"{self.id}-{size // 1024}k", context=size) for size in self.context_presets),
                *self.context_variants]

    def context_aliases(self):
        return {variant.id: variant.context for variant in self.fixed_contexts() if variant.enabled}

    def loop_pass_limit(self):
        cfg = self.engine_config or {}
        if self.kind == "llm" and cfg.get("qwen4_loop_dynamic_depth") is True and cfg.get("qwen4_loop"):
            maximum = cfg.get("qwen4_loop_max_passes", 3)
            return maximum if maximum in (2, 3) else 1
        if self.kind == "llm" and "--loop-dynamic" in self.command and "--loop-passes" in self.command:
            at = self.command.index("--loop-passes") + 1
            if at < len(self.command) and self.command[at] in {"2", "3"}:
                return int(self.command[at])
        return 1


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with stage.open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def digest_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 240000).hex()


class Configuration:
    def __init__(self, base: Path, root: Path | None, profile_path: Path | None):
        self.base = base.absolute()
        self.root = root.absolute() if root else self.base.parent
        self.state = self.base / "state"
        self.settings_path = self.state / "settings.json"
        private = self.state / "service-secrets"
        self.service_secrets = (private / "credentials.json").is_file()
        self.credentials_path = (private if self.service_secrets else self.state) / "credentials.json"
        self.tunnel_credentials_path = self.credentials_path.with_name("tunnel.json")
        self.profile_path = profile_path
        if self.profile_path is None:
            profiles_dir = self.base / "profiles"
            self.profile_path = profiles_dir / "workstation.json"
            if not self.profile_path.is_file():
                local_profiles = list(profiles_dir.glob("*.json"))
                if len(local_profiles) == 1:
                    self.profile_path = local_profiles[0]
        self.settings = Settings.model_validate(read_json(self.settings_path, {}))
        self.startup = self.settings.model_copy(deep=True)
        self.credentials = read_json(self.credentials_path, {"keys": []})
        self.profiles = self.read_profiles()

    def read_profiles(self):
        path = self.profile_path
        if not path.is_file() and path.name == "workstation.json":
            path = PACKAGE_ROOT / "profiles" / "workstation.json"
        rows = read_json(path, [])
        by_id = {row["id"]: row for row in rows}
        base = by_id.get("bonsai-24k")
        if base:
            shared = Profile.model_validate(base)
            for name in ("bonsai-16k", "bonsai-32k", "bonsai-64k"):
                row = by_id.get(name)
                if not row:
                    continue
                old = Profile.model_validate(row)
                common = {"id", "title", "context", "enabled", "priority", "command", "details"}
                if old.model_dump(exclude=common) != shared.model_dump(exclude=common):
                    continue
                original = old.command.copy()
                for flag in ("--alias", "--ctx-size"):
                    if flag in original and flag in shared.command:
                        original[original.index(flag) + 1] = shared.command[shared.command.index(flag) + 1]
                variant = {"id": name, "context": old.context, "enabled": old.enabled, "legacy": True}
                if original != shared.command:
                    variant["command"] = old.command
                if old.priority != shared.priority:
                    variant["priority"] = old.priority
                if old.title != f"Bonsai 27B · {old.context // 1024}K":
                    variant["title"] = old.title
                base.setdefault("context_variants", []).append(variant)
                rows.remove(row)
            if base.get("context_variants") and base["title"] == "Bonsai 27B · 24K":
                base["title"] = "Bonsai 27B"
        profiles = [Profile.model_validate(row) for row in rows]
        result = {profile.id: profile for profile in profiles}
        if len(result) != len(profiles):
            raise ValueError("Duplicate model ID")
        self.selectors(result)
        return result

    @staticmethod
    def selectors(profiles):
        reserved = {"custom", *profiles}
        variants = {}
        modes = {}
        for profile in profiles.values():
            if len(profile.modes) > 1:
                for device in ("auto", *profile.modes):
                    name = f"{profile.id}-{device}"
                    if name in reserved:
                        raise ValueError(f"Duplicate virtual model ID: {name}")
                    modes[name] = (profile, device)
                    reserved.add(name)
        for profile in profiles.values():
            for entry in profile.fixed_contexts():
                if entry.id in reserved:
                    raise ValueError(f"Duplicate virtual model ID: {entry.id}")
                variants[entry.id] = (profile, entry)
                reserved.add(entry.id)
        return modes, variants

    def save_profile(self, identifier, data):
        old = self.profiles.get(identifier)
        if not old:
            raise KeyError(identifier)
        immutable = {"id", "kind", "adapter", "assets"}
        if set(data) - (set(type(old).model_fields) - immutable - {"context_presets"}):
            raise ValueError("This profile contains unsupported settings")
        combined = {**old.model_dump(), **data}
        if "context_variants" in data:
            combined["context_presets"] = []
        updated = Profile.model_validate(combined)
        legacy = {row.id for row in old.context_variants if row.legacy}
        if any(row.id not in legacy and row.legacy for row in updated.context_variants):
            raise ValueError("Only migrated profiles have legacy permissions")
        old.check_command(updated.command)
        if updated.kind == "llm" and updated.context is not None:
            args, flag = updated.context_arguments(updated.command)
            if int(args[args.index(flag) + 1]) != updated.context:
                raise ValueError(f"The default context and the value passed to {flag} must match")
        profiles = {**self.profiles, identifier: updated}
        modes, fixed = self.selectors(profiles)
        valid = {*profiles, *modes, *fixed}
        removed = self.model_targets() - valid
        if removed & set(self.settings.model_aliases.values()):
            raise ValueError("Update aliases that still refer to the removed context profiles")
        if set(self.settings.model_aliases) & valid:
            raise ValueError("A virtual model ID collides with an alias")
        default = self.settings.custom_model
        if default in removed:
            raise ValueError("The global custom model still uses this profile")
        if self.settings.compaction_wider_profile in removed:
            raise ValueError("Change the compaction fallback before removing its profile")
        if default == identifier and self.settings.custom_context > (updated.max_context or updated.context or 0):
            raise ValueError("The limit must include the context of the global custom model")
        previous = read_json(self.profile_path, None)
        overrides = self.settings.model_overrides.copy()
        for key in ("enabled", "priority"):
            if key in data and key in overrides.get(identifier, {}):
                overrides[identifier] = {**overrides[identifier], key: getattr(updated, key)}
        for variant in updated.context_variants:
            if "context_variants" in data and "enabled" in overrides.get(variant.id, {}):
                overrides[variant.id] = {**overrides[variant.id], "enabled": variant.enabled}
        atomic_json(self.profile_path, [row.model_dump() for row in profiles.values()])
        if overrides != self.settings.model_overrides:
            settings = self.settings.model_copy(update={"model_overrides": overrides})
            try:
                atomic_json(self.settings_path, settings.model_dump())
            except OSError:
                if previous is None:
                    self.profile_path.unlink(missing_ok=True)
                else:
                    atomic_json(self.profile_path, previous)
                raise
            self.settings = settings
        self.profiles = profiles
        return updated

    def model_targets(self):
        modes, fixed = self.selectors(self.profiles)
        return {*self.profiles, *modes, *fixed}

    def enabled_variant(self, profile, variant):
        return self.enabled(profile) and self.settings.model_overrides.get(variant.id, {}).get(
            "enabled", variant.enabled)

    def enabled(self, profile):
        return self.settings.model_overrides.get(profile.id, {}).get("enabled", profile.enabled)

    def priority(self, profile):
        return self.settings.model_overrides.get(profile.id, {}).get("priority", profile.priority)

    def save_settings(self, data):
        settings = Settings.model_validate(data)
        targets = self.model_targets()
        for model, overrides in settings.model_overrides.items():
            if (model not in targets and model not in self.settings.model_overrides) or set(overrides) - {"enabled", "priority"}:
                raise ValueError("Unknown model or override")
            enabled = overrides.get("enabled", True)
            priority = overrides.get("priority", 10)
            if type(enabled) is not bool or type(priority) is not int or not -100 <= priority <= 100:
                raise ValueError("Invalid model override")
        if settings.admin_host == "0.0.0.0" and not self.credentials.get("password"):
            raise ValueError("Change the initial administrator password before enabling LAN settings")
        if settings.model_aliases != self.settings.model_aliases:
            for alias, target in settings.model_aliases.items():
                if (not NAME.fullmatch(alias) or alias in self.profiles or alias == "custom"
                        or alias.endswith("-custom") or alias in targets or target not in targets):
                    raise ValueError("An alias needs a unique model name and an existing profile")
        if (settings.custom_model, settings.custom_context) != (self.settings.custom_model, self.settings.custom_context):
            profile, _ = self.resolve(settings.custom_model)
            if not profile or profile.kind != "llm":
                raise ValueError("The default custom model needs an existing LLM")
            self.with_context(profile, settings.custom_context)
        if settings.compaction_wider_enabled or settings.compaction_wider_profile:
            fallback, _ = self.compaction_profile(settings.compaction_wider_profile)
            if fallback is None:
                raise ValueError("Choose a configured LLM profile with a fixed context for compaction recovery")
        atomic_json(self.settings_path, settings.model_dump())
        self.settings = settings

    def check_admin(self, username, password):
        if not secrets.compare_digest(username.encode(), b"admin"):
            return False
        if not self.credentials.get("password"):
            return secrets.compare_digest(password.encode(), b"admin")
        current = digest_password(password, self.credentials["salt"])
        return secrets.compare_digest(current, self.credentials["password"])

    def save_credentials(self, data):
        atomic_json(self.credentials_path, data)
        self.credentials = data

    def change_password(self, password):
        if len(password) < 10 or len(password) > 1024:
            raise ValueError("Use a password of 10–1024 characters")
        salt = secrets.token_hex(16)
        self.save_credentials({**self.credentials, "salt": salt, "password": digest_password(password, salt)})

    def replacements(self, **values):
        return {"box": str(self.root), "models": str(self.root / "Models"),
                "engines": str(self.root / "Engines"), **values}

    def available(self, profile):
        replacements = self.replacements()
        return all(Path(path.format_map(replacements)).is_file() for path in profile.assets)

    def resolve(self, identifier, *, include_disabled=False):
        if not isinstance(identifier, str):
            raise ValueError("Invalid model ID")
        target = self.settings.model_aliases.get(identifier, identifier)
        if target in self.profiles:
            return self.profiles[target], None
        devices, variants = self.selectors(self.profiles)
        if target in variants:
            profile, entry = variants[target]
            if not include_disabled and not self.enabled_variant(profile, entry):
                return None, None
            command = entry.command or profile.command
            if entry.legacy and "--alias" in command:
                command = command.copy()
                command[command.index("--alias") + 1] = entry.id
            profile = profile.model_copy(update={"command": command})
            profile = self.with_context(profile, entry.context, arbitrary=True)
            if entry.legacy:
                priority = entry.priority if entry.priority is not None else profile.priority
                profile = profile.model_copy(update={"id": entry.id, "enabled": True, "priority": priority})
            return profile, None
        if target in devices:
            return devices[target]
        base, _, mode = target.rpartition("-")
        target = self.settings.model_aliases.get(base, base)
        if mode in {"cpu", "gpu", "auto"} and target in self.profiles and len(self.profiles[target].modes) > 1:
            return self.profiles[target], mode
        return None, None

    def context_profile(self, selector):
        _, variants = self.selectors(self.profiles)
        return variants.get(self.settings.model_aliases.get(selector, selector))

    def compaction_profile(self, selector):
        if selector not in self.model_targets():
            return None, None
        profile, device = self.resolve(selector, include_disabled=True)
        if profile and profile.kind == "llm" and profile.adapter == "http" and profile.context:
            return profile, device
        return None, None

    @staticmethod
    def with_context(profile, length, *, arbitrary=False):
        maximum = profile.max_context or profile.context
        args, flag = profile.context_arguments(profile.command)
        if (type(length) is not int or maximum is None or length < 2048 or length > maximum
                or (not arbitrary and length % 256) or flag not in args):
            raise ValueError(f"Context must be between 2048 and {maximum} tokens" +
                             ("" if arbitrary else " and a multiple of 256"))
        args = args.copy()
        args[args.index(flag) + 1] = str(length)
        update = {"context": length}
        if flag == "--max-context":
            update["engine_config"] = {**profile.engine_config, "args": args}
        else:
            update["command"] = args
        return profile.model_copy(update=update)
