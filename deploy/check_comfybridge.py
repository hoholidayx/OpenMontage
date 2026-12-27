"""NAS discovery-only verification. Does not call any MCP tool or create a generation job."""
from contextlib import closing
import json
import tempfile
import time

from lib.paths import PROJECTS_DIR
from tools._comfybridge import client, image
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
    print(json.dumps(dict(tool=tool.name, status=tool.get_status().value, enabled=config.enabled,
                          models=schema["model"]["enum"], presets=schema["preset"]["enum"],
                          max_references=schema.get("images", {}).get("maxItems"),
                          pose_control=schema.get("pose_control", {}).get("type") == "boolean",
                          tts=registry.get("tts_selector").fallback_tools)))


if __name__ == "__main__":
    main()
