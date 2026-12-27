"""Export the minimum Pi speech client and Studio-hosted demo aliases for private deployment."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

REVISION = "929dc85546a19d4c95a492c734a0df1616f486b5"


def stage(client: Path, config: Path, dest: Path):
    commit = subprocess.check_output(["git", "-C", client, "rev-parse", "HEAD"], text=True).strip()
    if commit != REVISION:
        raise SystemExit("Unexpected Pi client revision")
    backend = json.loads(config.read_text())["backends"]["studio"]
    voices = {k: backend["voices"][k] for k in ("demo", "demo-alt")}
    if not all(v["ref_audio"].startswith("/") and "ref_file" not in v for v in voices.values()):
        raise SystemExit("Only Studio-side reference paths are supported")
    settings = {"defaultVoice": "demo", "defaultBackend": "studio",
                "backends": {"studio": {**backend, "voices": voices}}}
    dependency = client / "node_modules/typebox"
    if json.loads((dependency / "package.json").read_text())["version"] != "1.3.27":
        raise SystemExit("Install the pinned Pi dependencies first")
    dest.mkdir(mode=0o700)
    (dest / "src").mkdir()
    for rel in ["package.json", *(f"src/{name}.ts" for name in
                                  ("request", "config", "adapters", "audio", "store", "speech", "startup"))]:
        (dest / rel).write_bytes(subprocess.check_output(["git", "-C", client, "show", f"{commit}:{rel}"]))
    shutil.copytree(dependency, dest / "node_modules/typebox")
    (dest / "config.json").write_text(json.dumps(settings))
    (dest / "config.json").chmod(0o600)


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path.home() / ".pi/agent/pi-tts-generation/config.json", Path(sys.argv[2]))
