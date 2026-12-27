"""Native OpenMontage provider for locally managed ComfyBridge image jobs."""
from __future__ import annotations

import sqlite3
import time

from jsonschema import Draft7Validator

from lib.paths import PROJECTS_DIR
from tools._comfybridge import client, image, jobs
from tools.base_tool import (
    BaseTool, Determinism, ResourceProfile, ResumeSupport, ToolResult, ToolRuntime,
    ToolStability, ToolStatus, ToolTier,
)

_PATH = {"type": "string", "minLength": 1}
_DIM = {"type": "integer", "minimum": 64, "maximum": 2048, "multipleOf": 32}


class ComfyBridgeImage(BaseTool):
    name = "comfybridge_image"
    capability = "image_generation"
    provider = "comfybridge"
    tier = ToolTier.GENERATE
    stability = ToolStability.BETA
    runtime = ToolRuntime.HYBRID
    determinism = Determinism.STOCHASTIC
    resume_support = ResumeSupport.FROM_CHECKPOINT
    resource_profile = ResourceProfile(network_required=True)
    dependencies = ["env:COMFYBRIDGE_MCP_URL", "env:COMFYBRIDGE_STATE_DIR", "env:COMFYBRIDGE_IMAGE_ENABLED"]
    install_instructions = "Configure the local ComfyBridge deployment. See deploy/comfybridge-image-plan.md."
    agent_skills = ["comfybridge-image"]
    capabilities = ["generate_image", "text_to_image", "image_to_image", "image_edit"]
    supports = {"image_edit": True, "pose_control": True, "multiple_references": True}
    best_for = ["LAN ChatR Omni images and ordered reference edits", "Explicit depth-guided pose edits"]
    side_effects = ["persists private image jobs and snapshots", "submits LAN jobs", "writes project PNG"]
    user_visible_verification = ["Check image fidelity, framing and pose against the ordered references"]
    strict_inputs = True
    input_schema = {
        "type": "object", "required": ["prompt", "output_path"], "additionalProperties": False,
        "properties": {
            "prompt": {"type": "string", "pattern": r"\S", "maxLength": 8000},
            "model": {"enum": list(client.MODELS)}, "model_name": {"enum": list(client.MODELS)},
            "preset": {"enum": list(client.PRESETS)}, "aspect_ratio": {"enum": image.RATIOS},
            "width": _DIM, "height": _DIM, "n": {"type": "integer", "const": 1},
            "generation_mode": {"enum": ["generate", "edit"]},
            "image_path": _PATH,
            "image_paths": {"type": "array", "items": _PATH, "minItems": 1, "maxItems": 10},
            "pose_control": {"type": "boolean"},
            "seed": {"type": "integer", "minimum": 0, "maximum": 2**64 - 1},
            "external_task_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "poll_timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
            "output_path": _PATH, "project_dir": _PATH, "scene_id": {}, "task_context": {},
            "operation": {"const": "generate"}, "preferred_tool": {"const": "comfybridge_image"},
            "preferred_provider": {"enum": ["auto", "comfybridge"]},
            "hosting_provider": {"const": "comfybridge"},
            "allowed_providers": {"type": "array", "contains": {"const": "comfybridge"}},
        },
    }

    def get_status(self):
        config = client.settings(PROJECTS_DIR)
        if not config:
            return ToolStatus.UNAVAILABLE
        return ToolStatus.AVAILABLE if config.enabled else ToolStatus.DEGRADED

    def execute(self, inputs):
        started = time.monotonic()
        config = client.settings(PROJECTS_DIR)
        if not config or not config.enabled:
            return ToolResult(success=False, error="ComfyBridge image generation disabled or unconfigured.")
        invalid = next(Draft7Validator(self.input_schema).iter_errors(inputs), None)
        if invalid:
            return ToolResult(success=False, error=f"Invalid ComfyBridge input ({invalid.validator}).")
        try:
            data = jobs.run(config, PROJECTS_DIR, inputs)
        except client.BridgeError as exc:
            data = {"error_code": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
            data = {"error_code": "invalid_path_or_storage"}
        elapsed = round(time.monotonic() - started, 3)
        if "error_code" in data:
            return ToolResult(success=False, error=f"ComfyBridge: {data['error_code']}",
                              data=data, duration_seconds=elapsed)
        return ToolResult(success=True, data=data, artifacts=[data["output"]], model=data["model"],
                          seed=int(data["seed_used"]), duration_seconds=elapsed, from_cache=data["from_cache"])
