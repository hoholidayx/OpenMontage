"""Studio Breeze speech via the installed Pi speech client, without a Pi agent."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import urlsplit
import wave

from jsonschema import Draft7Validator

from lib.paths import PROJECTS_DIR
from tools.base_tool import (
    BaseTool, Determinism, ResourceProfile, ResumeSupport, ToolResult, ToolRuntime,
    ToolStatus, ToolTier,
)


def _load_settings():
    root = Path(os.environ["BREEZE_RUNTIME"])
    state = Path(os.environ["BREEZE_STATE_DIR"])
    config = json.loads((root / "config.json").read_text(encoding="utf-8"))
    backend = config["backends"]["studio"]
    endpoint = urlsplit(backend["baseURL"])
    host = ipaddress.IPv4Address(endpoint.hostname)
    if not any(host in ipaddress.ip_network(net) for net in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"
    )) or not endpoint.port or backend["baseURL"] != f"http://{host}:{endpoint.port}/v1":
        raise ValueError("Expected a LAN Studio origin")
    if (backend["adapter"] != "breeze-mlx" or not backend["model"]
            or config["defaultBackend"] != "studio" or config["defaultVoice"] not in backend["voices"]
            or backend.get("ensureStarted") is not True):
        raise ValueError("Missing Studio settings")
    if not all((root / "src" / f"{name}.ts").is_file() for name in
               ("speech", "store", "request", "audio", "startup", "adapters", "config")):
        raise ValueError("Pi speech runtime missing")
    if (not state.is_dir() or not os.access(state, os.W_OK) or not shutil.which("node")
            or not (root / "node_modules/typebox/package.json").is_file()):
        raise ValueError("Missing node or writable task store")
    return config, backend


def _settings():
    # Missing or invalid private configuration must not break registry discovery.
    try:
        return _load_settings()
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        return None


class BreezeTTS(BaseTool):
    name = "breeze_tts"
    capability = "tts"
    provider = "breeze"
    tier = ToolTier.VOICE
    runtime = ToolRuntime.HYBRID
    resource_profile = ResourceProfile(network_required=True)
    resume_support = ResumeSupport.FROM_CHECKPOINT
    determinism = Determinism.SEEDED
    # Pi owns cache identity (including voice revision and reference mapping).
    # Avoid the generic file cache, which cannot see these external settings.
    dependencies = ["cmd:node", "env:BREEZE_RUNTIME", "env:BREEZE_STATE_DIR"]
    install_instructions = "Mount the Studio Pi speech runtime and private task store. See deploy/tts.md."
    agent_skills = ["breeze-tts"]
    capabilities = ["text_to_speech"]
    best_for = ["Local Mandarin narration on Mac Studio", "seeded WAV samples"]
    supports = {"native_audio": True, "voice_cloning": True, "timestamps": False}
    side_effects = ["may start Studio speech", "persists local Pi tasks", "writes project WAV"]
    user_visible_verification = ["Check the speaker, pronunciation and final words"]
    input_schema = {
        "type": "object",
        "required": ["text", "output_path"],
        "properties": {
            "text": {"type": "string", "pattern": r"\S"},
            "output_path": {"type": "string", "minLength": 1},
            "voice": {"type": "string", "minLength": 1},
            "voice_id": {"type": "string", "minLength": 1},
            "model_id": {"type": "string"},
            "instructions": {"type": "string"},
            "instruct": {"type": "string"},
            "speed": {"type": "number", "minimum": 0.8, "maximum": 1.25},
            "seed": {"type": "integer", "minimum": 0, "maximum": 4294967295},
            "request_id": {"type": "string", "minLength": 1},
            "output_format": {"const": "wav"},
            "input_type": {"const": "text"},
            "timestamps": {"const": False},
            "sample_mode": {"type": "boolean"},
        },
    }

    def get_status(self):
        return ToolStatus.AVAILABLE if _settings() else ToolStatus.UNAVAILABLE

    def get_info(self):
        info = super().get_info()
        settings = _settings()
        if settings:
            config, backend = settings
            info.update(voices=list(backend["voices"]), default_voice=config["defaultVoice"],
                        model_catalog={backend["model"]: {}})
        return info

    def execute(self, inputs):
        started = time.monotonic()
        settings = _settings()
        if not settings:
            return ToolResult(success=False, error=self.install_instructions)
        error = next(Draft7Validator(self.input_schema).iter_errors(inputs), None)
        if error:
            return ToolResult(success=False, error=f"Invalid Breeze input: {error.json_path} ({error.validator})")
        context = {"operation", "preferred_tool", "preferred_provider", "allowed_providers",
                   "hosting_provider", "task_context", "project_dir", "scene_id"}
        if (inputs.get("operation", "generate") != "generate"
                or inputs.keys() - self.input_schema["properties"].keys() - context):
            return ToolResult(success=False, error="Unsupported Breeze control")
        config, backend = settings
        args = {k: inputs[k] for k in ("text", "speed", "seed") if k in inputs}
        for key, alias in (("voice", "voice_id"), ("instruct", "instructions")):
            if key in inputs and alias in inputs and inputs[key] != inputs[alias]:
                return ToolResult(success=False, error=f"{key} and {alias} disagree")
            if key in inputs or alias in inputs:
                args[key] = inputs.get(key, inputs.get(alias))
        args.setdefault("voice", config["defaultVoice"])
        if args["voice"] not in backend["voices"] or inputs.get("model_id", backend["model"]) != backend["model"]:
            return ToolResult(success=False, error="Unknown Studio model or voice")
        try:
            path = Path(inputs["output_path"])
            if not path.is_absolute() and path.parts[:1] == ("projects",):
                path = PROJECTS_DIR.joinpath(*path.parts[1:])
            relative = path.absolute().relative_to(PROJECTS_DIR.absolute())
            output = path.resolve()
            if (len(relative.parts) < 2 or ".." in relative.parts or path.is_symlink()
                    or output.relative_to(PROJECTS_DIR.resolve()).parts[:1] != relative.parts[:1]
                    or output.suffix.lower() != ".wav" or output.is_dir()):
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            return ToolResult(success=False, error="Breeze requires a project-local .wav output_path")
        payload = {"args": args, "output": str(output), "requestId": inputs.get("request_id")}
        try:
            proc = subprocess.run(
                ["node", str(Path(__file__).with_suffix(".mjs"))],
                input=json.dumps(payload), text=True, capture_output=True, timeout=900, check=True,
            )
            data = json.loads(proc.stdout)
            elapsed = round(time.monotonic() - started, 3)
            if data["state"] != "completed":
                return ToolResult(success=False, data=data, error=data.get("error", data["state"]),
                                  duration_seconds=elapsed, seed=data.get("seed"))
            with wave.open(str(output), "rb") as wav:
                if (wav.getsampwidth() != 2 or wav.getnframes() == 0
                        or wav.getframerate() != data["sample_rate"] or wav.getnchannels() != data["channels"]
                        or wav.getnframes() / wav.getframerate() != data["audio_duration_seconds"]):
                    raise ValueError
                wav.setpos(wav.getnframes() - 1)
                if len(wav.readframes(1)) != wav.getnchannels() * 2:
                    raise ValueError
            data.update(output=str(output), provider=self.provider, format="wav")
            return ToolResult(success=True, data=data, artifacts=[str(output)], model=data["model"],
                              seed=data["seed"], duration_seconds=elapsed, from_cache=data["cached"])
        except (OSError, EOFError, ValueError, KeyError, wave.Error, subprocess.SubprocessError):
            return ToolResult(success=False, error="Breeze task or WAV verification interrupted. "
                              "Resume with identical inputs to check the saved job.")
