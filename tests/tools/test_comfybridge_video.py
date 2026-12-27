"""Offline H3 integration. All requests must terminate at this loopback fixture."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

from PIL import Image
import pytest
import requests

from tools._comfybridge import client, mp4, video
from tools._comfybridge.video_client import VideoClient
from tools.base_tool import ToolStatus
from tools.video import comfybridge_video as provider
from tools.video.video_selector import VideoSelector


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    root = tmp_path_factory.mktemp("clips")
    results = {}
    for audio in (True, False):
        target = root / f"{audio}.mp4"
        args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=24"]
        if audio:
            args += ["-f", "lavfi", "-i", "anullsrc=r=32000:cl=stereo", "-c:a", "aac"]
        subprocess.run([*args, "-t", str(22/24), "-c:v", "libx264", "-threads", "1", str(target)], check=True)
        results[audio] = target.read_bytes()
    return results


@pytest.fixture
def lab(tmp_path, clips, monkeypatch):
    project = tmp_path / "projects/demo"
    project.mkdir(parents=True)
    state = tmp_path / "private"
    state.mkdir()
    for name, color in (("a", "blue"), ("b", "green")):
        Image.new("RGB", (64, 64), color).save(project / (name + ".png"))
    frames = dict.fromkeys(("first_frame", "last_frame", "first_and_last"), "guided")
    shared = dict(fps=24, frames=124, max_frames=240, output_audio="generated")
    models = {video.OMNI: dict(shared, modes=dict(frames, references="refs", mixed="refs")),
              video.DWD: dict(shared, modes=dict.fromkeys(frames, "dwd"), generate_audio={"default": True})}
    output = project / "assets/video/test.mp4"
    ctx = SimpleNamespace(project=project, output=output, state=state, remote=str(uuid.uuid4()),
                          calls=[], gets=[], submissions=[], tools=set(client.VIDEO_TOOLS),
                          caps=dict(models=models, default_model=video.OMNI),
                          errors={}, receipt={}, status={}, result={}, lookup=None,
                          args=dict(prompt="offline", frames=20, resolution="64x64",
                                    output_path=str(output)), clip=clips[True], broken=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, obj, status=200):
            raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4" if isinstance(obj, bytes) else "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def receipt(self):
            return dict(task_id=ctx.remote, workflow=ctx.workflow, version="v1", state="queued",
                        requested_frames=20, frames=22, fps=24, duration=22/24,
                        requested_resolution="64x64", actual_resolution="64x64",
                        render_resolution="64x64", warnings=[dict(code="timing_unverified")]) | ctx.receipt

        def do_GET(self):
            ctx.gets.append(self.path)
            if self.path == "/api/v1/video/capabilities":
                return self.send(ctx.caps)
            if self.path.startswith("/api/v1/jobs?"):
                assert parse_qs(urlsplit(self.path).query) == {"request_key": [ctx.submissions[0]["request_id"]]}
                return self.send(ctx.lookup if ctx.lookup is not None else {"items": [self.receipt()]})
            assert self.path == f"/api/v1/jobs/{ctx.remote}/result"
            self.send(ctx.clip[:-1] if ctx.broken else ctx.clip)

        def do_POST(self):
            assert self.path == "/mcp"
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg["method"]
            if method == "notifications/initialized":
                return self.send({}, 202)
            if method == "initialize":
                result = dict(protocolVersion="2025-11-25")
            elif method == "tools/list":
                result = {"tools": [dict(name=name, inputSchema={}) for name in ctx.tools]}
            else:
                assert method == "tools/call"
                name, args = msg["params"]["name"], msg["params"]["arguments"]
                ctx.calls.append(name)
                if name == "video_capabilities":
                    assert args == {}
                    data = ctx.caps
                elif name == "video_submit":
                    ctx.submissions.append(args)
                    ctx.workflow = ("dwd" if args["model"] == video.DWD else
                                    "refs" if args.get("reference_images") else "guided")
                    data = self.receipt()
                elif name == "video_status":
                    assert args == {"task_id": ctx.remote}
                    data = self.receipt() | dict(state="completed", status_detail=dict(
                        next_action="fetch_result", timing=dict(queued_seconds=0, running_seconds=1))) | ctx.status
                else:
                    assert name == "video_result" and args == {"task_id": ctx.remote}
                    data = dict(task_id=ctx.remote, download_path=f"/api/v1/jobs/{ctx.remote}/result",
                                bytes=len(ctx.clip), mime_type="video/mp4",
                                sha256=hashlib.sha256(ctx.clip).hexdigest()) | ctx.result
                result = {"structuredContent": data}
                if ctx.errors.get(name):
                    error = ctx.errors[name].pop(0)
                    if isinstance(error, int):
                        return self.send({}, error)
                    result = dict(isError=True, structuredContent=dict(error_code=error))
            self.send(dict(jsonrpc="2.0", id=msg["id"], result=result))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        address = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(provider, "PROJECTS_DIR", project.parent)
        for key, value in dict(OPENMONTAGE_VIDEO_TOOL="comfybridge_video",
                               COMFYBRIDGE_MCP_URL=address + "/mcp", COMFYBRIDGE_STATE_DIR=str(state),
                               COMFYBRIDGE_VIDEO_ENABLED="1", COMFYBRIDGE_VIDEO_CONCURRENCY="1",
                               COMFYBRIDGE_IMAGE_ENABLED="0", COMFYBRIDGE_VIDEO_MODEL=video.OMNI).items():
            monkeypatch.setenv(key, value)
        send = requests.Session.send

        def guard(session, req, **kw):
            assert req.url.startswith(address + "/") and not session.trust_env and not kw["allow_redirects"]
            return send(session, req, **kw)

        monkeypatch.setattr(requests.Session, "send", guard)
        monkeypatch.setattr("tools.video._shared.upload_image_fal", lambda *a: pytest.fail("External upload"))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        try:
            yield ctx
        finally:
            server.shutdown()
            thread.join()


def run(lab, **kwargs):
    return VideoSelector().execute({**lab.args, **kwargs})


def first(lab, **kwargs):
    return run(lab, reference_image_path="a.png", **kwargs)


def test_discovery_switch_independent(lab, monkeypatch):
    monkeypatch.setenv("COMFYBRIDGE_IMAGE_ENABLED", "1")
    monkeypatch.setenv("COMFYBRIDGE_VIDEO_ENABLED", "0")
    tool = provider.ComfyBridgeVideo()
    assert tool.get_status() == ToolStatus.DEGRADED
    assert not first(lab).success and not tool.execute(lab.args).success
    with pytest.raises(client.BridgeError):
        VideoClient(client.settings(lab.project.parent), time.monotonic() + 10)
    probe = VideoClient(client.settings(lab.project.parent, video=True), time.monotonic() + 10)
    assert probe.capabilities() == lab.caps
    with pytest.raises(client.BridgeError):
        probe.submit("x", {})
    with pytest.raises(client.BridgeError):
        probe.lookup("x")
    probe.close()
    assert not lab.calls and lab.gets == ["/api/v1/video/capabilities"]
    assert not list(lab.state.iterdir())


@pytest.mark.parametrize("mode, inputs", [
    ("first_frame", dict(reference_image_path="a.png")),
    ("last_frame", dict(last_image_path="b.png")),
    ("first_and_last", dict(reference_image_path="a.png", last_image_path="b.png")),
    ("references", dict(reference_image_paths=["a.png"])),
    ("mixed", dict(reference_image_paths=["b.png", "a.png", "b.png"],
                   reference_image_path="a.png", last_image_path="b.png")),
])
def test_routes_and_results(lab, mode, inputs):
    rank = run(lab, operation="rank", **inputs)
    assert len(rank.data["rankings"]) == 1 and not lab.calls
    result = run(lab, external_task_id="clip", **inputs)
    assert result.success, result.error
    data = result.data
    assert data["task_id"] == lab.remote and data["request_id"] != lab.remote
    assert data["selected_tool"] == "comfybridge_video" and data["input_mode"] == mode
    assert data["fallback_tools"] == ["comfybridge_video"]
    assert data["required_agent_skills"] == ["comfybridge-video"]
    assert data["requested_frames"] == 20 and data["frames"] == 22
    assert data["duration"] == 22/24 and data["audio_sample_rate"] == 32000
    assert data["queued_seconds"] == 0 and data["running_seconds"] == 1
    assert data["warnings"] == [{"code": "timing_unverified"}]
    assert result.artifacts == [str(lab.output)] and lab.output.read_bytes() == lab.clip
    assert result.cost_usd == 0 and result.model == video.OMNI
    args = lab.submissions[0]
    assert "generate_audio" not in args and args["request_id"] == data["request_id"]
    if mode == "mixed":
        assert args["reference_images"] == [args["last_frame"], args["first_frame"], args["last_frame"]]
    assert run(lab, external_task_id="clip", **inputs).from_cache
    assert not run(lab, external_task_id="clip", prompt="different", **inputs).success
    assert lab.calls == ["video_capabilities", "video_submit", "video_status", "video_result"]


def test_dwd_silent_and_seconds(lab, clips):
    lab.clip = clips[False]
    lab.receipt.update(generate_audio=False)
    del lab.args["frames"]
    result = run(lab, last_image_path="b.png", model=video.DWD, duration="0.82", sound="off")
    assert result.success and result.data["audio_channels"] == 0
    assert lab.submissions[0]["generate_audio"] is False and lab.submissions[0]["duration"] == .82


@pytest.mark.parametrize("args, timing", [({}, (124, 124)), (dict(duration=10), (240, 243)),
                                           (dict(duration=5), (120, 124)), (dict(frames=48), (48, 56))])
def test_frame_grid(args, timing):
    assert video.timing(args) == timing


@pytest.mark.parametrize("kwargs", [
    dict(preferred_provider="fal"), dict(preferred_tool="comfyui_video"), dict(allowed_providers=["stock"]),
    dict(operation="text_to_video"), dict(operation="video_edit"), dict(operation="reference_to_video"),
    dict(model=video.DWD, reference_image_paths=["b.png"]), dict(generate_audio=False), dict(sound="off"),
    dict(model=video.DWD, generate_audio=True, sound="off"), dict(seed=1), dict(model="unknown"),
    dict(duration=1), dict(frames=241), dict(frames=0), dict(aspect_ratio="16:9"), dict(resolution="1920x1080"),
    dict(reference_audio_paths=["bad"]), dict(reference_video_paths=["bad"]), dict(image_url="https://invalid/"),
    dict(workflow_json="{}"), dict(reference_image_paths=["a.png"]*10), dict(output_path="/tmp/out.mp4"),
    dict(last_image_path="projects/other/a.png"), dict(output_path="projects/demo/assets/images/v.mp4"),
])
def test_rejections_before_network(lab, kwargs):
    assert not first(lab, **kwargs).success and not lab.calls and not lab.gets


def test_pinning_and_boundaries(lab):
    selector = VideoSelector()
    assert selector.fallback_tools == selector.fallback_tools_for({}) == ["comfybridge_video"]
    assert not run(lab).success
    (lab.project / "link").symlink_to(lab.state)
    assert not run(lab, last_image_path="link/file.png").success
    (lab.output.parent / "linked").symlink_to(lab.state)
    assert not first(lab, output_path=str(lab.output.parent / "linked/test.mp4")).success and not lab.calls


def test_capability_failure_never_falls_back(lab):
    lab.errors["video_capabilities"] = ["invalid_request"]
    assert not first(lab).success and not lab.gets and not lab.submissions
    del lab.caps["models"][video.OMNI]["modes"]["first_frame"]
    assert not first(lab).success and not lab.submissions


def test_legacy_capabilities(lab):
    lab.tools.remove("video_capabilities")
    assert first(lab).success
    assert lab.gets[0] == "/api/v1/video/capabilities"


def test_lost_ack(lab):
    lab.errors["video_submit"] = [503]
    result = first(lab)
    assert result.success and len(lab.submissions) == 1
    assert lab.gets[0] == "/api/v1/jobs?request_key=" + result.data["request_id"]


def test_crash_replay_only_after_empty_lookup(lab, monkeypatch):
    submit = VideoClient.submit

    def crash(self, *args):
        submit(self, *args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(VideoClient, "submit", crash)
        with pytest.raises(KeyboardInterrupt):
            first(lab)
    (lab.project / "a.png").unlink()
    lab.lookup = dict(items=[{}, {}])
    assert first(lab).data["error_code"] == "ambiguous_lookup" and len(lab.submissions) == 1
    lab.lookup = dict(items=[])
    assert first(lab).success and lab.submissions[0] == lab.submissions[1]


def test_timeout_followup_and_inspect(lab):
    lab.status = dict(state="unknown", status_detail={"next_action": "inspect"})
    a = first(lab)
    assert a.data["error_code"] == "inspect_job" and not a.artifacts
    lab.status = dict(state="queued", status_detail=dict(poll_after_seconds=.6, phase="queued"))
    b = first(lab, poll_timeout=.25)
    assert b.data["error_code"] == "timeout" and b.data["phase"] == "queued"
    assert not first(lab, external_task_id="new").success
    lab.status = {}
    c = first(lab)
    assert c.success and a.data["task_id"] == c.data["task_id"] and len(lab.submissions) == 1


@pytest.mark.parametrize("status", [dict(task_id=str(uuid.uuid4())), dict(workflow="other"), dict(version="v2"),
                                     dict(frames=124), dict(generate_audio=False), dict(state="expired")])
def test_mismatched_receipt_or_expiry(lab, status):
    lab.status = status
    assert not first(lab).success and not lab.gets


@pytest.mark.parametrize("metadata", [dict(download_path="http://example.org/v.mp4"), dict(bytes=-1),
                                       dict(task_id=str(uuid.uuid4())), dict(mime_type="image/png")])
def test_reject_result(lab, metadata):
    lab.result = metadata
    assert not first(lab).success and not lab.gets


def test_recover_download(lab):
    lab.broken = True
    assert not first(lab).success and not lab.output.exists()
    lab.broken = False
    assert first(lab).success and len(lab.gets) == 2 and lab.calls.count("video_result") == 1


@pytest.mark.parametrize("problem", ["hash", "audio", "frames", "size", "invalid"])
def test_verify_contents_before_publishing(lab, problem, clips):
    if problem == "hash":
        lab.result["sha256"] = "0" * 64
    elif problem == "audio":
        lab.clip = clips[False]
    elif problem == "frames":
        lab.args["frames"] = 48
        lab.receipt.update(requested_frames=48, frames=56, duration=56/24)
    elif problem == "size":
        lab.receipt.update(actual_resolution="128x64")
    else:
        lab.clip = b"invalid"
    assert not first(lab).success and not lab.output.exists()
    assert not list(lab.output.parent.glob("*.part"))


def test_concurrency_and_crash_after_publish(lab, monkeypatch):
    publish = mp4.publish

    def interrupt(*args):
        publish(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(mp4, "publish", interrupt)
        with pytest.raises(KeyboardInterrupt):
            first(lab)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: first(lab), range(2)))
    assert all(r.success and r.from_cache for r in results)
    assert len(lab.submissions) == len(lab.gets) == 1
    lab.output.write_bytes(b"conflict")
    assert not first(lab).success and lab.output.read_bytes() == b"conflict"


def test_accepted_task_never_replayed_on_invalid_parameters(lab):
    lab.receipt.update(frames=999)
    result = first(lab)
    assert result.data["error_code"] == "parameter_mismatch"
    assert result.data["task_id"] == lab.remote and result.data["state"] == "poll"
    lab.receipt.clear()
    assert first(lab).success and len(lab.submissions) == 1
    assert lab.gets == [f"/api/v1/jobs/{lab.remote}/result"]


def test_rejected_request_is_terminal(lab):
    lab.errors["video_submit"] = ["request_conflict"]
    for _ in range(2):
        assert first(lab).data["error_code"] == "request_conflict"
    assert len(lab.submissions) == 1 and not lab.gets


def test_disk_full_retries_download_only(lab, monkeypatch):
    with monkeypatch.context() as patch:
        def full(*args, **kwargs):
            raise OSError("no space")
        patch.setattr(mp4.os, "link", full)
        result = first(lab)
        assert not result.success and result.data["state"] == "download"
        assert not lab.output.exists() and not list(lab.output.parent.glob("*.part"))
    assert first(lab).success and len(lab.submissions) == 1 and len(lab.gets) == 2
