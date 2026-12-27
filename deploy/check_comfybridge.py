"""NAS discovery-only verification. Does not call any MCP tool or create a generation job."""
from contextlib import closing
import json
import tempfile
import time

from lib.paths import PROJECTS_DIR
from tools._comfybridge import client, image
from tools._comfybridge.video import resolve
from tools._comfybridge.video_client import VideoClient
from tools.tool_registry import registry


def main():
    config = client.settings(PROJECTS_DIR)
    if not config:
        raise SystemExit("Missing LAN configuration or private storage")
    registry.discover()
    selector = registry.get("image_selector")
    tool = registry.get("comfybridge_image")
    if selector.fallback_tools != [tool.name]:
        raise SystemExit("Image selector not pinned")
    with tempfile.TemporaryFile(dir=config.state) as scratch:
        scratch.write(b"ok")
        scratch.flush()
    with closing(client.Client(config, time.monotonic() + 15)) as probe:
        schema = probe.catalog()
    image.validate(schema, dict(model=config.model, preset=config.preset, size="auto", prompt="probe"), 0)
    video_config = client.settings(PROJECTS_DIR, video=True)
    video = registry.get("comfybridge_video")
    if not video_config or registry.get("video_selector").fallback_tools != [video.name]:
        raise SystemExit("Video configuration missing or selector not pinned")
    # The default discovery-only client uses GET even when generation is enabled.
    with closing(VideoClient(video_config, time.monotonic() + 15)) as probe:
        caps = probe.capabilities()
    resolve(dict(args={"model": video_config.model}, mode="first_frame", roles=["first_frame"]), caps)
    print(json.dumps(dict(video=video.name, status=video.get_status().value, enabled=video_config.enabled,
                          models={k: sorted(v["modes"]) for k, v in caps["models"].items()})))
    print(json.dumps(dict(tool=tool.name, status=tool.get_status().value, enabled=config.enabled,
                          models=schema["model"]["enum"], presets=schema["preset"]["enum"],
                          max_references=schema.get("images", {}).get("maxItems"),
                          pose_control=schema.get("pose_control", {}).get("type") == "boolean",
                          tts=registry.get("tts_selector").fallback_tools)))


if __name__ == "__main__":
    main()
