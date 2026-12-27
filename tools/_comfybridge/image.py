"""Normalize image options and verify the actual Bridge result."""
from __future__ import annotations

import base64
import re

from . import media
from .client import BridgeError, code

RATIOS = ["auto", "1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9"]


def normalize(settings, inputs, count):
    model = inputs.get("model", inputs.get("model_name", settings.model))
    if inputs.get("model_name", model) != model:
        raise BridgeError("model_conflict")
    if ("width" in inputs) != ("height" in inputs):
        raise BridgeError("missing_dimension")
    size = inputs.get("aspect_ratio", "auto")
    if "width" in inputs:
        if "aspect_ratio" in inputs:
            raise BridgeError("size_conflict")
        size = f"{int(inputs['width'])}x{int(inputs['height'])}"
    editing = inputs.get("generation_mode", "edit" if count else "generate") == "edit"
    if editing != bool(count):
        raise BridgeError("invalid_edit_inputs")
    args = dict(prompt=inputs["prompt"], model=model, preset=inputs.get("preset", settings.preset), size=size)
    if "seed" in inputs:
        args["seed"] = str(int(inputs["seed"]))
    if inputs.get("pose_control"):
        if (model != "chatr-omni" or count != 2
                or not all(key in args["prompt"] for key in ("<image1>", "<image2>"))):
            raise BridgeError("pose_requires_chatr_and_two_labelled_images")
        args["pose_control"] = True
    return args


def validate(schema, args, count):
    required = {"request_id", *args}
    if count:
        required.add("images")
    if not required.issubset(schema):
        raise BridgeError("missing_image_capability")
    for name in ("model", "preset"):
        if args[name] not in schema[name].get("enum", []):
            raise BridgeError("unsupported_" + name)
    for name in ("prompt", "size"):
        field = schema[name]
        if len(args[name]) > field.get("maxLength", 8000) or (
            "enum" in field and args[name] not in field["enum"]
        ):
            raise BridgeError("unsupported_" + name)
    if count and count > schema["images"].get("maxItems", 10):
        raise BridgeError("reference_limit")
    if args.get("pose_control") and schema["pose_control"].get("type") != "boolean":
        raise BridgeError("pose_control_unavailable")


def verify(args, data, content, pose, editing):
    images = [item for item in content if item.get("type") == "image"]
    if len(images) != 1 or images[0].get("mimeType") != "image/png":
        raise BridgeError("output_invalid")
    seed = data.get("seed_used")
    if (not isinstance(seed, str) or not re.fullmatch("[0-9]{1,20}", seed) or int(seed) >= 2**64
            or (not editing and "seed" in args and seed != args["seed"])
            or any(data.get(k) != args[k] for k in ("model", "preset"))):
        raise BridgeError("parameter_mismatch")
    if args.get("pose_control"):
        for key in ("pose_control_supported", "pose_control_applied"):
            if pose.get(key) is False or data.get(key, pose.get(key)) is not True:
                raise BridgeError(code(data.get("pose_control_reason", pose.get("pose_control_reason")),
                                       "pose_control_unverified"))
    elif data.get("pose_control_applied"):
        raise BridgeError("unexpected_pose_control")
    width, height = data.get("width"), data.get("height")
    if type(width) is not int or type(height) is not int or (
        "x" in args["size"] and args["size"] != f"{width}x{height}"
    ):
        raise BridgeError("size_mismatch")
    try:
        raw = base64.b64decode(images[0]["data"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise BridgeError("output_invalid") from None
    if media.sha(raw) != data.get("sha256"):
        raise BridgeError("digest_mismatch")
    media.png(raw, expected=(width, height))
    return raw, dict(width=width, height=height, sha256=data["sha256"], seed_used=seed,
                     model=data["model"], preset=data["preset"], size=args["size"],
                     pose_control_applied=bool(args.get("pose_control")))
