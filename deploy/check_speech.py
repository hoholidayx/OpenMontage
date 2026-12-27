"""Explicit NAS integration test. A cache miss synthesizes one local demo phrase."""

import argparse
import hashlib
import json
import subprocess

from lib.checkpoint import init_project
from lib.paths import PROJECTS_DIR
from tools.tool_registry import registry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="Use a separate sample for Python migration")
    args = parser.parse_args()
    registry.discover()
    selector = registry.get("tts_selector")
    if selector.fallback_tools != ["breeze_tts"]:
        raise SystemExit("Require a Breeze-only deployment")
    project = "nas-speech-smoke"
    if not (PROJECTS_DIR / project).exists():
        init_project(project, title="Studio 语音验收", pipeline_type="framework-smoke")
    output = PROJECTS_DIR / project / "assets/audio/studio.wav"
    inputs = {
        "text": "海边的灯塔亮了，远处的小船正在返航。",
        "voice": "demo", "instructions": "自然、平静地讲述。", "seed": 44,
        "output_path": str(output), "sample_mode": True,
    }
    if args.native:
        output = output.with_name("native.wav")
        inputs.update(text="微风吹过湖面，远处传来清脆的鸟鸣。", seed=45, output_path=str(output))
    prior = None
    for attempt in range(2):
        result = selector.execute(inputs)
        if not result.success:
            raise SystemExit(f"{result.error} {result.data}")
        assert result.data["selected_tool"] == "breeze_tts"
        assert result.artifacts == [str(output)] and result.cost_usd == 0
        assert result.data["sample_rate"] == 24000 and result.data["channels"] == 1
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        identity = (result.data["job_id"], digest)
        if attempt:
            assert result.from_cache and identity == prior
        prior = identity
        print(json.dumps({
            "output": str(output), "job": identity[0], "sha256": digest,
            "cached": result.from_cache, "elapsed": result.duration_seconds,
            "audio_seconds": result.data["audio_duration_seconds"], "params": result.data["parameters"],
        }, ensure_ascii=False))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                    "-f", "null", "-"], check=True)


if __name__ == "__main__":
    main()
