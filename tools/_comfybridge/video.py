"""H3 input roles, capability validation and public receipt fields."""
from __future__ import annotations

import math
import re

from .client import BridgeError, VIDEO_MODELS, code
from .video_client import valid_id

OMNI, DWD = VIDEO_MODELS


def slots(inputs):
    pairs = []
    for key, role in (("reference_image_path", "first_frame"), ("last_image_path", "last_frame")):
        if key in inputs:
            pairs.append((role, inputs[key]))
    guides = len(pairs)
    pairs.extend(("reference_images", path) for path in inputs.get("reference_image_paths", []))
    if not pairs:
        raise BridgeError("image_required")
    if len(pairs) > guides:
        return ("mixed" if guides else "references"), pairs
    return ("first_and_last" if guides == 2 else pairs[0][0]), pairs


def normalize(config, inputs):
    mode, pairs = slots(inputs)
    refs = mode in ("mixed", "references")
    operation = "reference_to_video" if refs else "image_to_video"
    if inputs.get("operation", operation) != operation:
        raise BridgeError("operation_conflict")
    model = inputs.get("model", inputs.get("model_name", config.model))
    if inputs.get("model_name", model) != model:
        raise BridgeError("model_conflict")
    if model == DWD and refs:
        raise BridgeError("dwd_requires_frame_guides")
    sound = inputs.get("sound")
    audio = inputs.get("generate_audio", sound != "off")
    if sound and audio != (sound == "on"):
        raise BridgeError("audio_conflict")
    args = dict(prompt=inputs["prompt"], model=model)
    if model == DWD:
        args["generate_audio"] = audio
    elif not audio:
        raise BridgeError("omni_requires_audio")
    if "duration" in inputs:
        if "frames" in inputs:
            raise BridgeError("timing_conflict")
        seconds = float(inputs["duration"])
        if not 0 < seconds <= 10:
            raise BridgeError("invalid_duration")
        args["duration"] = seconds
    if "frames" in inputs:
        args["frames"] = int(inputs["frames"])
    ratio = inputs.get("aspect_ratio")
    if "resolution" in inputs:
        w, h = map(int, re.split("[xX×]", inputs["resolution"]))
        if min(w, h) < 32 or w * h > 921600:
            raise BridgeError("invalid_resolution")
        if ratio:
            x, y = map(int, ratio.split(":"))
            if x * h != y * w:
                raise BridgeError("aspect_ratio_conflict")
        args["resolution"] = f"{w}x{h}"
    elif ratio:
        args["aspect_ratio"] = ratio
    return args, mode, pairs


def timing(args):
    requested = math.ceil(args["duration"] * 24) if "duration" in args else args.get("frames", 124)
    return requested, requested + (5 - requested) % 17


def resolve(request, capabilities):
    args = request["args"]
    model = args["model"]
    spec = capabilities["models"].get(model)
    if not spec:
        raise BridgeError("model_unavailable")
    workflow = spec["modes"].get(request["mode"])
    if not isinstance(workflow, str) or not re.fullmatch("[a-z0-9_-]{1,128}", workflow):
        raise BridgeError("input_mode_unavailable")
    roles = request["roles"]
    if (roles.count("reference_images") > spec.get("max_reference_images", 9)
            or len(roles) > spec.get("max_total_images", 11)):
        raise BridgeError("reference_limit")
    if spec.get("output_audio") != "generated" or (model == DWD and not spec.get("generate_audio")):
        raise BridgeError("audio_mode_unavailable")
    requested, delivered = timing(args)
    grid = spec.get("frame_grid", {})
    if (spec.get("fps") != 24 or spec.get("frames") != 124
            or requested > spec.get("max_frames", 240)
            or args.get("duration", 0) > spec.get("max_duration", 10)
            or (grid and (grid.get("start"), grid.get("step"), grid.get("round")) != (5, 17, "up"))
            or delivered > grid.get("max_output_frames", 243)):
        raise BridgeError("unsupported_timing")
    if "resolution" in args:
        w, h = map(int, args["resolution"].split("x"))
        if w * h > spec.get("max_output_pixels", 921600) or min(w, h) < spec.get("min_output_side", 32):
            raise BridgeError("invalid_resolution")
    return workflow


def bind(job, receipt):
    task_id, version = receipt.get("task_id"), receipt.get("version")
    if (not valid_id(task_id) or not isinstance(version, str) or not version
            or receipt.get("workflow") != job["workflow"]
            or job.get("task_id", task_id) != task_id or job.get("version", version) != version):
        raise BridgeError("task_mismatch")
    job.update(task_id=task_id, version=version)


def observe(job, receipt):
    args, info = job["request"]["args"], job["info"]
    requested, frames = timing(args)
    for key, expected in dict(requested_frames=requested, frames=frames, fps=24,
                              generate_audio=args.get("generate_audio", True)).items():
        if key in receipt and receipt[key] != expected:
            raise BridgeError("parameter_mismatch")
        info[key] = expected
    if "duration" in receipt and not math.isclose(receipt["duration"], frames / 24, abs_tol=.001):
        raise BridgeError("duration_mismatch")
    for key in ("requested_resolution", "actual_resolution", "render_resolution"):
        if key in receipt:
            size = receipt[key]
            if (not isinstance(size, str) or not re.fullmatch("[0-9]{1,5}x[0-9]{1,5}", size)
                    or info.get(key, size) != size):
                raise BridgeError("resolution_mismatch")
            info[key] = size
    if "resolution" in args and info.get("requested_resolution", args["resolution"]) != args["resolution"]:
        raise BridgeError("resolution_mismatch")
    requested_size = info.get("requested_resolution", args.get("resolution"))
    if requested_size and "actual_resolution" in info:
        for target, actual in zip(requested_size.split("x"), info["actual_resolution"].split("x")):
            if int(actual) % 2 or abs(int(actual) - int(target)) > 1:
                raise BridgeError("resolution_mismatch")
    detail = receipt.get("status_detail") or {}
    if detail.get("phase"):
        info["phase"] = code(detail["phase"])
    for key in ("queued_seconds", "running_seconds", "elapsed_seconds"):
        value = (detail.get("timing") or {}).get(key)
        if isinstance(value, (float, int)) and math.isfinite(value) and value >= 0:
            info[key] = value
    for scope in ("task", "phase"):
        estimate = (detail.get("eta") or {}).get(scope) or {}
        info.pop(scope + "_eta", None)
        if estimate:
            info[scope + "_eta"] = {k: estimate[k] for k in ("min_seconds", "max_seconds")
                                    if isinstance(estimate.get(k), (float, int))}
    if "warnings" in receipt:
        info["warnings"] = []
        for warning in (receipt["warnings"] or [])[:32]:
            if not isinstance(warning, dict):
                continue
            item = {"code": code(warning.get("code"))}
            for key in ("slot", "from", "to"):
                value = warning.get(key)
                if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,48}", value):
                    item[key] = value
            for key in ("pixels", "limit", "advisory_seconds"):
                if isinstance(warning.get(key), (int, float)):
                    item[key] = warning[key]
            info["warnings"].append(item)
    if isinstance(receipt.get("estimated_seconds"), (float, int)):
        info["estimated_seconds"] = receipt["estimated_seconds"]
