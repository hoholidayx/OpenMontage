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
    runtime = tmp_path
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
    monkeypatch.setenv("BREEZE_CONFIG", str(runtime / "config.json"))
    monkeypatch.setenv("BREEZE_STATE_DIR", str(tmp_path))
    return {"text": "你好", "output_path": str(root / "sample/assets/audio/a.wav"), "seed": 42}


def test_unconfigured(monkeypatch):
    monkeypatch.delenv("BREEZE_CONFIG", raising=False)
    assert BreezeTTS().get_status() == ToolStatus.UNAVAILABLE


def test_selector_is_pinned(studio, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    selector = TTSSelector()
    assert selector.fallback_tools == ["breeze_tts"]
    assert not selector.execute({**studio, "preferred_provider": "openai"}).success
    monkeypatch.delenv("BREEZE_CONFIG")
    assert not selector.execute(studio).success
    assert selector.get_status() == ToolStatus.UNAVAILABLE


@pytest.mark.parametrize("override", [
    {"seed": -1}, {"voice": "unregistered"}, {"speed": 1.26}, {"text": "   "},
    {"output_format": "mp3"}, {"instruct": "x", "instructions": "y"},
    {"ref_audio": "file"}, {"timestamps": True}, {"output_path": "/outside.wav"},
])
def test_invalid_inputs_do_not_submit(studio, override, monkeypatch):
    monkeypatch.setattr(breeze_tts.jobs, "run", lambda *a, **kw: pytest.fail("submitted"))
    result = BreezeTTS().execute({**studio, **override})
    assert not result.success and not result.artifacts


@pytest.fixture
def speech_server(studio, monkeypatch):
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
        config_path = Path(os.environ["BREEZE_CONFIG"])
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
    monkeypatch.setattr(breeze_tts.jobs, "run", lambda *a, **kw: pytest.fail("submitted"))
    assert not BreezeTTS().execute(studio).success
    assert not BreezeTTS().execute({**studio, "operation": "rank"}).success


def test_external_origin_is_unavailable(studio):
    path = Path(os.environ["BREEZE_CONFIG"])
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


def test_only_refused_connection_starts_studio(monkeypatch):
    from tools._breeze import studio as client

    calls = []
    states = iter([False, True, True])
    monkeypatch.setattr(client, "_ready", lambda *_: next(states))
    monkeypatch.setattr(client.subprocess, "run", lambda argv, **kw: calls.append(argv))
    for _ in range(2):
        client.ensure_ready("http://127.0.0.1:8002/v1")
    assert len(calls) == 1
    assert calls[0][0] == "/usr/bin/ssh" and "StrictHostKeyChecking=yes" in calls[0]
    assert calls[0][-2:] == ["127.0.0.1", "cd ~/workspace/tts-runtime && "
                             "TTS_HOST=127.0.0.1 TTS_PORT=8002 .venv/bin/python studio/service.py start"]


@pytest.mark.parametrize("problem", [TimeoutError, KeyError, ValueError])
def test_preflight_failure_never_starts_or_posts(studio, monkeypatch, problem):
    from tools._breeze import studio as client

    def fail(*args):
        raise problem

    monkeypatch.setattr(client, "_ready", fail)
    monkeypatch.setattr(client.subprocess, "run", lambda *a, **kw: pytest.fail("SSH"))
    monkeypatch.setattr(client, "synthesize", lambda *a: pytest.fail("POST"))
    result = BreezeTTS().execute(studio)
    assert not result.success and result.data["state"] == "failed"


def test_text_and_seed_survive_splitting(studio):
    from tools._breeze.request import make_plan, segment_text

    text = "  章节一。\r\n\n[轻声]" + "雨停了，树上的雨滴落到了地上。"*27 + "\n" + "再"*98 + "[笑]。🌿\n最后一句。  "
    backend = breeze_tts._settings()[1]
    plan = make_plan(backend, {"voice": "demo", "text": text, "seed": 44})
    pieces = list(segment_text(plan))
    assert "".join(pieces) == text and pieces[0] == "  章节一。\r\n\n"
    assert any("[笑]" in p for p in pieces)
    assert any(p["params"]["max_tokens"] > 375 for p in plan["segments"])
    assert [p["params"]["seed"] for p in plan["segments"]] == list(range(44, 44 + len(pieces)))


@pytest.mark.parametrize("persisted", [True, False])
def test_interrupt_after_post(studio, speech_server, monkeypatch, persisted):
    from tools._breeze import jobs

    save, synth = jobs._save, jobs.studio.synthesize

    def interrupt(db, task):
        if task["index"] == 1:
            raise KeyboardInterrupt
        save(db, task)

    def lose_reply(*args):
        synth(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if persisted:
            patch.setattr(jobs, "_save", interrupt)
        else:
            patch.setattr(jobs.studio, "synthesize", lose_reply)
        with pytest.raises(KeyboardInterrupt):
            BreezeTTS().execute(studio)
    result = BreezeTTS().execute(studio)
    assert result.success is persisted
    assert result.data["state"] == ("completed" if persisted else "uncertain")
    assert len(speech_server) == 2


def test_duplicate_calls_share_one_post(studio, speech_server):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: BreezeTTS().execute(studio), range(4)))
    assert all(r.success for r in results)
    assert len({r.data["job_id"] for r in results}) == 1
    assert len(speech_server) == 2


def test_service_lock_rechecks_shared_segment(studio, speech_server):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda i: BreezeTTS().execute(
            {**studio, "output_path": str(Path(studio["output_path"]).with_name(f"{i}.wav"))}
        ), range(4)))
    assert all(r.success for r in results)
    assert len({r.data["job_id"] for r in results}) == 4
    assert len(speech_server) == 2


def test_blocked_assembly_resumes_after_repair(studio, speech_server, monkeypatch):
    from tools._breeze import audio

    def fail(*args):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(audio, "publish", fail)
        first = BreezeTTS().execute(studio)
    assert not first.success and first.data["state"] == "blocked"
    second = BreezeTTS().execute(studio)
    assert second.success and second.data["job_id"] == first.data["job_id"]
    assert len(speech_server) == 2


def test_no_node_or_pi_and_no_new_seed_on_resume(studio, speech_server, monkeypatch):
    monkeypatch.setenv("PATH", "")
    del studio["seed"]
    first = BreezeTTS().execute(studio)
    again = BreezeTTS().execute(studio)
    assert first.success and again.success and first.seed == again.seed
    assert again.from_cache and len(speech_server) == 2


def test_bad_audio_rejected():
    from tools._breeze.audio import Audio, decode

    wav = Audio(24000, 1, b"\x01\x01" * 12000).encode()
    for invalid in (wav + wav, wav[:-1], Audio(24000, 1, bytes(24000)).encode(),
                    Audio(24000, 1, b"\x01\x01" * 1920).encode()):
        with pytest.raises(ValueError):
            decode(invalid, 375)
    with pytest.raises(ValueError):
        decode(wav, 7)
