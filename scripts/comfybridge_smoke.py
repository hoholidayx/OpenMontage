"""Run one opt-in ComfyBridge acceptance fixture through the NAS registry."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import resource
import time

from lib import checkpoint
from lib.paths import PROJECTS_DIR
from lib.pipeline_loader import get_stage_tools, load_pipeline
from tools.tool_registry import registry

PIPELINE = "comfybridge-smoke"
PERSON = "assets/images/fast.png"
BALL = "assets/images/quality.png"
BLUE = "assets/images/edit.png"
DEPTH = "assets/images/raised-arms-depth.png"
IMAGES = {
    "fast": dict(prompt="Full body editorial illustration of one fictional adult woman mechanic, short black bob, "
                 "orange work coveralls, dark ankle boots. Facing camera, standing straight with both arms down, "
                 "feet apart, whole figure from head to soles visible, centered on a plain pale blue background. "
                 "Clean bold shapes, soft left studio light, no lettering.", seed=417),
    "quality": dict(prompt="One shiny scarlet rubber ball with a single thin white equator stripe, centered on a "
                    "light cyan studio floor against a seamless cyan backdrop. Soft contact shadow, softbox on the "
                    "left, eye level product photograph, negative space on all sides. No writing or logo.",
                    seed=419, preset="quality"),
    "edit": dict(prompt="In <image1> change only the red rubber ball to cobalt blue. Preserve its white stripe, "
                 "size, framing, reflection, cyan floor, lighting and contact shadow.", image_path=BALL),
    "pair": dict(prompt="Place the red ball from <image1> on the left and the blue ball from <image2> on the "
                 "right side by side on the same cyan floor. Both balls equal size, preserve the white markings, "
                 "eye level camera and soft studio lighting.", image_paths=[BALL, BLUE]),
    "pose": dict(prompt="Use <image1> as the character reference and <image2> as the pose depth map. Show the "
                 "same adult mechanic raising both arms overhead in a wide V, matching the pose in <image2>. "
                 "Preserve the orange coveralls, facial identity, illustration style and pale blue background, "
                 "full length front view with hands and feet in frame.", image_paths=[PERSON, DEPTH], pose_control=True),
}
FIRST = dict(reference_image_path=BALL)
LAST = dict(last_image_path=BALL)
VIDEOS = {
    "first": dict(**FIRST, prompt="The scarlet rubber ball bounces once and lands with a soft rubber thump."),
    "last": dict(**LAST, prompt="A scarlet striped rubber ball rolls to the center with a faint rolling sound and stops."),
    "both": dict(**FIRST, **LAST, prompt="The ball rises briefly and drops back to its starting point with a thump."),
    "refs": dict(reference_image_paths=[BALL, BLUE], prompt="The red ball from <Picture 1> and blue ball from "
                  "<Picture 2> gently bump together on the cyan floor with a soft rubber tap."),
    "mixed": dict(**FIRST, reference_image_paths=[BLUE], prompt="The blue ball from <Picture 1> rolls in from "
                  "the right to gently tap the red one with a soft clack."),
    "silent": dict(**FIRST, model="minimax-h3-dwd", generate_audio=False,
                   prompt="The scarlet ball rolls a short distance to the right and stops."),
}


def inputs(project, case):
    if case in IMAGES:
        kind, path = "image", f"assets/images/{case}.png"
        params = dict(model="chatr-omni", preset="fast", width=512, height=512)
        params.update(IMAGES[case])
        if "image_path" in params or "image_paths" in params:
            params["generation_mode"] = "edit"
    else:
        kind, path = "video", f"assets/video/{case}.mp4"
        params = dict(model="minimax-h3-omni", resolution="320x320", frames=22)
        params.update(VIDEOS[case])
        params["prompt"] += " Locked camera, preserve the cyan background and lighting. No music or voices."
    params.update(preferred_tool=f"comfybridge_{kind}", external_task_id=case, scene_id=case,
                  output_path=str(project / path))
    return kind, params


def preflight():
    registry.discover()
    manifest = load_pipeline(PIPELINE)
    tools = get_stage_tools(manifest, "assets")
    print(json.dumps(registry.capability_coverage(tools)))
    for kind in ("image", "video"):
        target = f"comfybridge_{kind}"
        selector = registry.get(f"{kind}_selector")
        if (selector.fallback_tools != [target] or registry.get(target).get_status().value != "available"
                or selector.get_status().value != "available"):
            raise SystemExit(f"{target} must be available and pinned")
    if registry.uncovered_capabilities(tools):
        raise SystemExit("Missing test capability")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("case", choices=["check", *IMAGES, *VIDEOS])
    parser.add_argument("--live", action="store_true", help="Allow this single case to use LAN inference")
    parser.add_argument("--wait", type=int, default=900)
    args = parser.parse_args()
    if not re.fullmatch("bridge-test-[a-z0-9-]{1,48}", args.project):
        parser.error("Use a dedicated bridge-test- project")
    preflight()
    if args.case == "check":
        return
    if not args.live:
        parser.error("Live inference requires --live and explicit operator approval")
    project = PROJECTS_DIR / args.project
    if not project.exists():
        if args.case != "fast" or project.is_symlink():
            parser.error("Start with fast in a fresh test project")
        checkpoint.init_project(args.project, title="ComfyBridge · NAS 验收", pipeline_type=PIPELINE)
    if project.is_symlink() or json.loads((project / "project.json").read_text())["pipeline_type"] != PIPELINE:
        parser.error("Expected a dedicated test project")
    if checkpoint.get_next_stage(PROJECTS_DIR, args.project, PIPELINE) != "assets":
        parser.error("This run is already complete")
    state = project / "checkpoint_assets.json"
    current = json.loads(state.read_text()) if state.exists() else {}
    if current.get("status", "in_progress") != "in_progress":
        parser.error("Review pending or stage closed")
    manifest = current.get("artifacts", {}).get("asset_manifest", dict(
        version="1.0", assets=[], metadata={"receipts": {}}, total_cost_usd=0))
    kind, params = inputs(project, args.case)
    if not current:
        checkpoint.write_checkpoint(PROJECTS_DIR, args.project, "assets", "in_progress", {})
    start = time.monotonic()
    result = registry.get(kind + "_selector").execute(dict(params, poll_timeout=args.wait))
    data = {k: v for k, v in result.data.items() if k not in (
        "provider_score", "selection_reason", "required_agent_skills", "related_skills", "alternatives_considered")}
    print(json.dumps(dict(ok=result.success, error=result.error, data=data, seconds=round(time.monotonic()-start, 3),
                          peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss), ensure_ascii=False))
    if not result.success:
        raise SystemExit(1)
    path = Path(params["output_path"])
    if (result.artifacts != [str(path)] or data["selected_tool"] != params["preferred_tool"]
            or result.cost_usd or data["state"] != "completed"):
        raise SystemExit("Unexpected delivery or route")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(262144):
            digest.update(block)
    if digest.hexdigest() != data["sha256"]:
        raise SystemExit("Delivery digest changed")
    receipts = manifest["metadata"]["receipts"]
    if args.case in receipts:
        previous = receipts[args.case]
        if not result.from_cache or any(data.get(k) != previous.get(k) for k in ("task_id", "request_id", "sha256")):
            raise SystemExit("Unexpected task or digest on repeat")
        return
    receipts[args.case] = dict(data, inputs=params, call_seconds=result.duration_seconds)
    item = dict(id=args.case, scene_id=args.case, type=kind, source_tool=data["selected_tool"],
                provider="comfybridge", path=str(path.relative_to(project)), prompt=params["prompt"],
                model=result.model, resolution=f"{data['width']}x{data['height']}", cost_usd=result.cost_usd)
    if kind == "image":
        item["seed"] = int(data["seed_used"])
    else:
        item["duration_seconds"] = data["duration"]
    manifest["assets"].append(item)
    checkpoint.write_checkpoint(PROJECTS_DIR, args.project, "assets", "in_progress",
                                {"asset_manifest": manifest}, metadata={"partial_progress": {
                                    "completed_scene_ids": list(receipts), "total": len(IMAGES) + len(VIDEOS)}})


if __name__ == "__main__":
    main()
