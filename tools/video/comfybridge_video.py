"""Local H3 image-guided video for OpenMontage."""
from __future__ import annotations

import shutil
import sqlite3
import time

from jsonschema import Draft7Validator

from lib.paths import PROJECTS_DIR
from tools._comfybridge import client, video, video_jobs
from tools.base_tool import (
    BaseTool, Determinism, ResourceProfile, ResumeSupport, ToolResult, ToolRuntime,
    ToolStability, ToolStatus, ToolTier,
)

_PATH = {"type": "string", "minLength": 1}


class ComfyBridgeVideo(BaseTool):
    name = "comfybridge_video"
    capability = "video_generation"
    provider = "comfybridge"
    tier = ToolTier.GENERATE
    stability = ToolStability.BETA
    runtime = ToolRuntime.HYBRID
    determinism = Determinism.STOCHASTIC
    resume_support = ResumeSupport.FROM_CHECKPOINT
    resource_profile = ResourceProfile(network_required=True)
    dependencies = ["env:COMFYBRIDGE_MCP_URL", "env:COMFYBRIDGE_STATE_DIR", "env:COMFYBRIDGE_VIDEO_ENABLED",
                    "cmd:ffmpeg", "cmd:ffprobe"]
    install_instructions = "Configure the NAS Bridge and local video storage. See deploy/comfybridge-video-plan.md."
    agent_skills = ["comfybridge-video"]
    capabilities = ["image_to_video", "reference_to_video"]
    supports = {"image_to_video": True, "reference_to_video": True, "native_audio": True}
    best_for = ["LAN H3 frame guidance", "Omni reference or mixed images", "DWD silent video"]
    side_effects = ["stores input snapshots", "submits one LAN video job", "writes verified MP4"]
    user_visible_verification = ["Review motion, guide fidelity, duration and audio content"]
    input_schema = {
        "type": "object", "required": ["prompt", "output_path"], "additionalProperties": False,
        "properties": {
            "operation": {"enum": capabilities},
            "prompt": {"type": "string", "pattern": r"\S", "maxLength": 8000},
            "model": {"enum": list(client.VIDEO_MODELS)}, "model_name": {"enum": list(client.VIDEO_MODELS)},
            "reference_image_path": _PATH, "last_image_path": _PATH,
            "reference_image_paths": {"type": "array", "items": _PATH, "maxItems": 9},
            "duration": {"oneOf": [{"type": "number", "exclusiveMinimum": 0, "maximum": 10},
                                   {"type": "string", "pattern": r"^[0-9]+(?:\.[0-9]+)?$", "maxLength": 20}]},
            "frames": {"type": "integer", "minimum": 1, "maximum": 240},
            "generate_audio": {"type": "boolean"}, "sound": {"enum": ["on", "off"]},
            "aspect_ratio": {"type": "string", "pattern": r"^[1-9][0-9]{0,3}:[1-9][0-9]{0,3}$"},
            "resolution": {"type": "string", "pattern": r"^[0-9]{2,5}[xX×][0-9]{2,5}$"},
            "poll_timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 7200},
            "external_task_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "output_path": _PATH, "project_dir": _PATH, "scene_id": {}, "task_context": {},
            "preferred_tool": {"const": name}, "preferred_provider": {"enum": ["auto", provider]},
            "hosting_provider": {"const": provider}, "preferred_provider_gap": {"type": "number"},
            "allowed_providers": {"type": "array", "contains": {"const": provider}},
        },
    }

    def get_status(self):
        config = client.settings(PROJECTS_DIR, video=True)
        if not config or not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
            return ToolStatus.UNAVAILABLE
        return ToolStatus.AVAILABLE if config.enabled else ToolStatus.DEGRADED

    def is_operation_available(self, operation):
        return operation in self.capabilities

    def accepts_video_input(self, inputs):
        # Local validation for both ranking and execution. No uploads or network discovery here.
        config = client.settings(PROJECTS_DIR, video=True)
        if not config:
            return False
        params = dict(inputs)
        params.pop("target_operation", None)
        params.setdefault("output_path", "rank.mp4")
        if not Draft7Validator(self.input_schema).is_valid(params):
            return False
        try:
            video.normalize(config, params)
            return True
        except (client.BridgeError, KeyError, ValueError, TypeError):
            return False

    def execute(self, inputs):
        started = time.monotonic()
        config = client.settings(PROJECTS_DIR, video=True)
        if not config or not config.enabled or self.get_status() != ToolStatus.AVAILABLE:
            return ToolResult(success=False, error="ComfyBridge video generation disabled or unconfigured.")
        invalid = next(Draft7Validator(self.input_schema).iter_errors(inputs), None)
        if invalid:
            return ToolResult(success=False, error=f"Invalid ComfyBridge video input ({invalid.validator}).")
        try:
            data = video_jobs.run(config, PROJECTS_DIR, inputs)
        except client.BridgeError as exc:
            data = {"error_code": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
            data = {"error_code": "invalid_path_or_storage"}
        elapsed = round(time.monotonic() - started, 3)
        if "error_code" in data:
            return ToolResult(success=False, error=f"ComfyBridge video: {data['error_code']}",
                              data=data, duration_seconds=elapsed)
        return ToolResult(success=True, data=data, artifacts=[data["output"]], model=data["model"],
                          duration_seconds=elapsed, from_cache=data["from_cache"])
