"""Run one opt-in ComfyBridge acceptance fixture through the NAS registry."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import re
import resource
import time
from pathlib import Path

from lib import checkpoint
from lib.paths import PROJECTS_DIR
from lib.pipeline_loader import get_stage_tools, load_pipeline
from tools._comfybridge import media, video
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
    "wide": dict(prompt="Wide shot. Zoom out to show the adult mechanic from <image1> at 65 percent of canvas "
                 "height, generous empty pale blue space above and below. Match both arms raised in a V from "
                 "the depth map <image2>. Show all fingers, palms and both boots. Keep the short black bob, "
                 "orange coveralls and graphic illustration style.", image_paths=[PERSON, DEPTH], pose_control=True),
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
    "hold": dict(**FIRST, frames=36, prompt="Start exactly as <Picture 1>. The red ball is already centered "
                 "on the cyan floor and completely visible from the first frame. Hold still briefly, then "
                 "roll slowly to the right with a gentle rolling sound. Keep the entire ball in frame."),
}


def depth_fixture(project):
    """Orthographically project a synthetic mannequin into a near-white depth buffer."""
    import numpy as np
    from PIL import Image

    y, x = np.ogrid[:512, :512]
    depth = np.zeros((512, 512), dtype=np.float32)

    def ellipsoid(cx, cy, rx, ry, rz, z=136):
        d = 1 - ((x-cx)/rx)**2 - ((y-cy)/ry)**2
        np.maximum(depth, np.where(d > 0, z+rz*np.sqrt(np.maximum(d, 0)), 0), out=depth)

    def limb(x0, y0, x1, y1, r0, r1):
        for t in np.linspace(0, 1, 40):
            r = r0+(r1-r0)*t
            ellipsoid(x0+(x1-x0)*t, y0+(y1-y0)*t, r, r, r*1.2)

    ellipsoid(256, 105, 29, 37, 36, 150)
    ellipsoid(256, 144, 15, 23, 17)
    ellipsoid(256, 195, 51, 52, 40)
    ellipsoid(256, 234, 38, 55, 33)
    ellipsoid(256, 265, 47, 38, 38)
    for sign in (-1, 1):
        def col(delta):
            return 256+sign*delta
        limb(col(41), 166, col(93), 113, 17, 13)
        limb(col(93), 113, col(134), 55, 13, 9)
        ellipsoid(col(141), 42, 12, 20, 11, 148)
        limb(col(23), 275, col(35), 365, 23, 16)
        limb(col(35), 365, col(48), 465, 16, 11)
        ellipsoid(col(53), 474, 20, 13, 22, 151)
    buffer = io.BytesIO()
    Image.fromarray(depth.astype("uint8")).convert("RGB").save(buffer, "PNG")
    target = project / DEPTH
    if media.existing(project.parent, target) is None:
        media.publish(project.parent, target, buffer.getvalue())
    if media.existing(project.parent, target) != media.sha(buffer.getvalue()):
        raise SystemExit("Unexpected pose guide in test project")


def fixture_plan():
    """Backlot review cards, one per case. Still cards get a one-second viewing slot."""
    labels = {
        "fast": "ChatR Fast · 人物原图", "quality": "ChatR Quality · 红球",
        "edit": "单图编辑 · 红变蓝", "pair": "双图编辑 · 左红右蓝", "pose": "姿态深度图 · 双臂上举",
        "first": "Omni · 首帧", "last": "Omni · 尾帧", "both": "Omni · 首尾帧",
        "refs": "Omni · 两张独立参考", "mixed": "Omni · 首帧与独立参考", "silent": "DWD · 无音轨",
        "hold": "Omni · 首帧停留与帧数对齐", "wide": "姿态复测 · 留白构图",
    }
    scenes, start = [], 0
    for case in [*IMAGES, *VIDEOS]:
        end = start + (1 if case in IMAGES else video.timing({"frames": VIDEOS[case].get("frames", 22)})[1] / 24)
        scenes.append(dict(id=case, type="generated", description=labels[case],
                           start_seconds=start, end_seconds=end))
        start = end
    return dict(version="1.0", scenes=scenes)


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
    if project.is_symlink() or (project / "project.json").is_symlink():
        parser.error("Expected a dedicated test project")
    with (project / "project.json").open("rb") as marker:
        identity = json.load(marker)
        if identity["pipeline_type"] != PIPELINE or identity["project_id"] != args.project:
            parser.error("Expected a dedicated test project")
        try:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another acceptance case is active")
        run_case(project, args, parser)


def run_case(project, args, parser):
    if checkpoint.get_next_stage(PROJECTS_DIR, args.project, PIPELINE) != "assets":
        parser.error("This run is already complete")
    state = project / "checkpoint_assets.json"
    if state.is_symlink():
        parser.error("Unexpected checkpoint link")
    current = json.loads(state.read_text()) if state.exists() else {}
    if current.get("status", "in_progress") != "in_progress":
        parser.error("Review pending or stage closed")
    manifest = current.get("artifacts", {}).get("asset_manifest", dict(
        version="1.0", assets=[], metadata={"receipts": {}}, total_cost_usd=0))
    kind, params = inputs(project, args.case)
    if not current:
        checkpoint.write_checkpoint(PROJECTS_DIR, args.project, "assets", "in_progress",
                                    {"scene_plan": fixture_plan()})
    if params.get("pose_control"):
        depth_fixture(project)
    for path in [params.get("image_path"), params.get("reference_image_path"), params.get("last_image_path"),
                 *params.get("image_paths", []), *params.get("reference_image_paths", [])]:
        if not path or path == DEPTH:
            continue
        receipt = manifest["metadata"]["receipts"].get(Path(path).stem)
        if not receipt or media.existing(project.parent, project / path) != receipt["sha256"]:
            parser.error("Run and verify the synthetic source case first")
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
                                {"asset_manifest": manifest, "scene_plan": fixture_plan()}, metadata={"partial_progress": {
                                    "completed_scene_ids": list(receipts), "total": len(IMAGES) + len(VIDEOS)}})


if __name__ == "__main__":
    main()
