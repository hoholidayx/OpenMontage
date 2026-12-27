"""Breeze tests use synthetic local PCM, never Studio or cloud accounts."""

import io
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import wave

import pytest

from tools.audio import breeze_tts
from tools.audio.breeze_tts import BreezeTTS
from tools.audio.tts_selector import TTSSelector
from tools.base_tool import ToolStatus


@pytest.fixture
def studio(tmp_path, monkeypatch):
    runtime = tmp_path / "pi"
    runtime.mkdir()
    (runtime / "src").mkdir()
    (runtime / "node_modules/typebox").mkdir(parents=True)
    (runtime / "node_modules/typebox/package.json").touch()
    for name in ("speech", "store", "request", "audio", "startup", "adapters", "config"):
        (runtime / "src" / f"{name}.ts").touch()
    backend = {
        "model": "test-breeze", "baseURL": "http://127.0.0.1:8002/v1", "adapter": "breeze-mlx",
        "speed": "local", "ensureStarted": True,
        "voices": {"demo": {"revision": "v1", "ref_audio": "/fixture.wav", "ref_text": "fixture-secret-transcript"}},
    }
    config = {"defaultVoice": "demo", "defaultBackend": "studio", "backends": {"studio": backend}}
    (runtime / "config.json").write_text(json.dumps(config))
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr(breeze_tts, "PROJECTS_DIR", root)
    monkeypatch.setenv("OPENMONTAGE_TTS_TOOL", "breeze_tts")
    monkeypatch.setenv("BREEZE_RUNTIME", str(runtime))
    monkeypatch.setenv("BREEZE_STATE_DIR", str(tmp_path))
    return {"text": "你好", "output_path": str(root / "sample/assets/audio/a.wav"), "seed": 42}


def test_unconfigured(monkeypatch):
    monkeypatch.delenv("BREEZE_RUNTIME", raising=False)
    assert BreezeTTS().get_status() == ToolStatus.UNAVAILABLE


def test_selector_is_pinned(studio, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    selector = TTSSelector()
    assert selector.fallback_tools == ["breeze_tts"]
    assert not selector.execute({**studio, "preferred_provider": "openai"}).success
    monkeypatch.delenv("BREEZE_RUNTIME")
    assert not selector.execute(studio).success
    assert selector.get_status() == ToolStatus.UNAVAILABLE


@pytest.mark.parametrize("override", [
    {"seed": -1}, {"voice": "unregistered"}, {"speed": 1.26}, {"text": "   "},
    {"output_format": "mp3"}, {"instruct": "x", "instructions": "y"},
    {"ref_audio": "file"}, {"timestamps": True}, {"output_path": "/outside.wav"},
])
def test_invalid_inputs_do_not_submit(studio, override, monkeypatch):
    monkeypatch.setattr(breeze_tts.subprocess, "run", lambda *a, **kw: pytest.fail("submitted"))
    result = BreezeTTS().execute({**studio, **override})
    assert not result.success and not result.artifacts


@pytest.fixture
def speech_server(studio, monkeypatch):
    source = Path(os.getenv("TEST_PI_SPEECH", ".runtime/pi-speech"))
    if not (source / "src/store.ts").is_file():
        pytest.skip("set TEST_PI_SPEECH to the pinned Pi client checkout with typebox installed")
    root = Path(os.environ["BREEZE_RUNTIME"])
    for name in ("src", "node_modules", "package.json"):
        if name == "node_modules":
            (root / "node_modules/typebox/package.json").unlink()
            (root / "node_modules/typebox").rmdir()
            (root / name).rmdir()
        if name == "src":
            for file in (root / name).iterdir():
                file.unlink()
            (root / name).rmdir()
        (root / name).symlink_to((source / name).resolve())
    requests = []
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", ""))
        wav.writeframes(b"\x10\x01" * 12000)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("X-Pi-Speech-Submit")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"paths":{"/v1/audio/speech":{"post":{}}}}')

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"truncated" if body["input"] == "bad" else audio.getvalue())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        config_path = root / "config.json"
        config = json.loads(config_path.read_text())
        config["backends"]["studio"]["baseURL"] = f"http://127.0.0.1:{server.server_port}/v1"
        config_path.write_text(json.dumps(config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join()


def test_selector_and_pi_protocol(studio, speech_server):
    args = {**studio, "text": "一。\n二。", "instructions": "轻声", "seed": 4294967295}
    first = TTSSelector().execute(args)
    assert first.success, first.error
    assert first.cost_usd == 0 and not first.from_cache
    assert first.data["selected_tool"] == "breeze_tts"
    assert first.data["audio_duration_seconds"] == 1.35
    assert first.artifacts == [studio["output_path"]]
    assert "fixture-secret-transcript" not in json.dumps(first.data)
    assert speech_server[::2] == [("/openapi.json", "1")] * 2
    for (path, body), text, seed in zip(speech_server[1::2], ["一。\n", "二。"], [4294967295, 0]):
        assert path == "/v1/audio/speech"
        assert body == dict(input=text, seed=seed, model="test-breeze", max_tokens=375, stream=False,
                            ref_audio="/fixture.wav", ref_text="fixture-secret-transcript", response_format="wav",
                            temperature=0.85, top_p=1, top_k=50, instruct="轻声")
    Path(first.artifacts[0]).unlink()
    again = TTSSelector().execute(args)
    assert again.success and again.from_cache and again.data["job_id"] == first.data["job_id"]
    assert Path(again.artifacts[0]).is_file() and len(speech_server) == 4


def test_uncertain_is_not_reposted(studio, speech_server):
    args = {**studio, "text": "bad"}
    first = BreezeTTS().execute(args)
    again = BreezeTTS().execute(args)
    assert not first.success and not again.success and again.data["state"] == "uncertain"
    assert again.data["job_id"] == first.data["job_id"]
    assert len(speech_server) == 2 and not Path(studio["output_path"]).exists()


def test_symlink_escape_and_wrong_operation_fail_before_dispatch(studio, tmp_path, monkeypatch):
    project = tmp_path / "projects" / "sample"
    project.mkdir()
    (project / "assets").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(breeze_tts.subprocess, "run", lambda *a, **kw: pytest.fail("submitted"))
    assert not BreezeTTS().execute(studio).success
    assert not BreezeTTS().execute({**studio, "operation": "rank"}).success


def test_external_origin_is_unavailable(studio):
    path = Path(os.environ["BREEZE_RUNTIME"]) / "config.json"
    path.write_text(path.read_text().replace("127.0.0.1", "example.org"))
    assert BreezeTTS().get_status() == ToolStatus.UNAVAILABLE
    assert TTSSelector().get_status() == ToolStatus.UNAVAILABLE


def test_seeded_segment_reused_for_local_speed(studio, speech_server):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg needed for local speed adjustment")
    first = BreezeTTS().execute(studio)
    assert first.success
    faster = BreezeTTS().execute({**studio, "speed": 1.2})
    assert faster.success and faster.from_cache
    assert faster.data["speed_mode"] == "local"
    assert faster.data["job_id"] != first.data["job_id"]
    assert 0 < faster.data["audio_duration_seconds"] < first.data["audio_duration_seconds"]
    assert len(speech_server) == 2
