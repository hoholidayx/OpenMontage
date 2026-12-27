"""Offline MCP fixture only. No GPU, LAN credentials or model server."""
import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import time
from types import SimpleNamespace

from PIL import Image
import pytest
import requests

from tools._comfybridge import client, jobs, media
from tools.base_tool import ToolStatus
from tools.graphics import comfybridge_image as provider
from tools.graphics.image_selector import ImageSelector


def picture(color="red", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (128, 64), color).save(buf, fmt)
    return buf.getvalue()


def catalog():
    props = dict(request_id={}, prompt={"maxLength": 8000}, seed={}, size={},
                 images={"maxItems": 10}, pose_control={"type": "boolean"},
                 model={"enum": ["chatr-omni", "qwen-image-2.1"]}, preset={"enum": ["fast", "quality"]})
    return {"tools": [
        dict(name=name, inputSchema={"properties": props if name == "image_submit" else {"task_id": {}}})
        for name in sorted(client.IMAGE_TOOLS)
    ]}


def failure(reason):
    return dict(isError=True, structuredContent=dict(error_code=reason))


@pytest.fixture
def lab(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    project = root / "demo"
    state = tmp_path / "private"
    project.mkdir(parents=True)
    state.mkdir()
    output = project / "assets/images/scene.png"
    ctx = SimpleNamespace(calls=[], methods=[], catalog=catalog(), project=project, output=output,
                          store=state, replies={}, args=dict(prompt="fixture", output_path=str(output)))
    ctx.png = picture()
    ctx.meta = dict(model="chatr-omni", preset="fast", width=128, height=64,
                    seed_used="42", sha256=sha256(ctx.png).hexdigest())
    ctx.content = [dict(type="image", mimeType="image/png", data=base64.b64encode(ctx.png).decode())]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == "/mcp"
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg["method"]
            ctx.methods.append(method)
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = dict(protocolVersion="2025-11-25")
            elif method == "tools/list":
                result = ctx.catalog
            else:
                assert method == "tools/call"
                name, args = msg["params"]["name"], msg["params"]["arguments"]
                ctx.calls.append((name, args))
                task = args.get("request_id", args.get("task_id"))
                if ctx.replies.get(name):
                    action = ctx.replies[name].pop(0)
                    if isinstance(action, int):
                        self.send_response(action)
                        self.end_headers()
                        return
                    result = action if "isError" in action else dict(structuredContent={"task_id": task, **action})
                elif name == "image_submit":
                    result = dict(structuredContent=dict(task_id=task, state="queued"))
                elif name == "image_status":
                    result = dict(structuredContent=dict(task_id=task, state="completed",
                                  status_detail={"timing": {"running_seconds": 1.5}}))
                elif name == "image_result":
                    result = dict(structuredContent={"task_id": task, **ctx.meta}, content=ctx.content)
                else:
                    raise AssertionError(name)
            payload = json.dumps(dict(jsonrpc="2.0", id=msg["id"], result=result)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        monkeypatch.setattr(provider, "PROJECTS_DIR", root)
        for key, val in dict(OPENMONTAGE_IMAGE_TOOL="comfybridge_image",
                             COMFYBRIDGE_IMAGE_ENABLED="1", COMFYBRIDGE_MCP_URL=url,
                             COMFYBRIDGE_STATE_DIR=str(state), COMFYBRIDGE_IMAGE_MODEL="chatr-omni",
                             COMFYBRIDGE_IMAGE_CONCURRENCY="1", COMFYBRIDGE_IMAGE_PRESET="fast").items():
            monkeypatch.setenv(key, val)
        send = requests.Session.send

        def local(session, req, **kw):
            assert req.url == url and not session.trust_env and not kw.get("allow_redirects")
            return send(session, req, **kw)

        monkeypatch.setattr(requests.Session, "send", local)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        try:
            yield ctx
        finally:
            server.shutdown()
            thread.join()


def run(lab, **kw):
    return ImageSelector().execute({**lab.args, **kw})


def edit(lab):
    (lab.project / "character.png").write_bytes(picture("blue"))
    (lab.project / "depth.jpg").write_bytes(picture("green", "JPEG"))
    return dict(image_paths=["character.png", "depth.jpg"], generation_mode="edit", pose_control=True,
                prompt="<image1> subject, <image2> depth", preset="quality")


def test_discovery_only_and_no_fallback(lab, monkeypatch):
    monkeypatch.setenv("COMFYBRIDGE_IMAGE_ENABLED", "0")
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    selector = ImageSelector()
    assert selector.fallback_tools == ["comfybridge_image"]
    tool = provider.ComfyBridgeImage()
    assert tool.get_status() == ToolStatus.DEGRADED
    assert not run(lab).success and not tool.execute(lab.args).success
    assert not lab.methods
    probe = client.Client(client.settings(lab.project.parent), time.monotonic()+10)
    assert "images" in probe.catalog()
    with pytest.raises(client.BridgeError):
        probe.call("image_submit", "test", {})
    probe.close()
    assert lab.methods == ["initialize", "notifications/initialized", "tools/list"]
    assert not list(lab.store.iterdir())


@pytest.mark.parametrize("extra", [
    {"preferred_provider": "openai"}, {"preferred_tool": "comfyui_image"},
    {"allowed_providers": ["stock"]}, {"hosting_provider": "fal.ai"},
    {"model": "wrong"}, {"generation_mode": "edit"}, {"generation_mode": "precise_edit"},
    {"image_url": "http://example.org/a.png"}, {"workflow_json": "{}"}, {"n": 2},
    {"pose_control": True}, {"negative_prompt": "x"}, {"width": 128}, {"width": 120, "height": 100},
    {"aspect_ratio": "4:5"}, {"seed": -1}, {"seed": 2**64}, {"preset": "turbo"},
    {"output_path": "/tmp/bad.png"}, {"output_path": "projects/demo/assets/images/../x.png"},
    {"image_path": "projects/other/image.png"}, {"image_path": "http://example.org/x.png"},
    {"output_path": "projects/demo/assets/images/file.jpg"}, {"prompt": " "},
    {"width": 128, "height": 64, "aspect_ratio": "2:3"},
])
def test_rejected_before_network(lab, extra):
    assert not run(lab, **extra).success
    assert not lab.methods


def test_rank_and_idempotent_result(lab):
    rank = run(lab, operation="rank")
    assert rank.success and len(rank.data["rankings"]) == 1 and not lab.methods
    args = dict(seed=42, width=128, height=64, external_task_id="shot", model_name="chatr-omni")
    result = run(lab, **args)
    assert result.success, result.error
    assert result.artifacts == [str(lab.output)] and lab.output.read_bytes() == lab.png
    assert result.data["selected_tool"] == "comfybridge_image"
    assert result.data["required_agent_skills"] == ["comfybridge-image"]
    assert result.data["running_seconds"] == 1.5 and result.seed == 42 and result.cost_usd == 0
    assert [k for k, _ in lab.calls] == ["image_submit", "image_status", "image_result"]
    assert lab.calls[0][1] == dict(request_id=result.data["task_id"], prompt="fixture",
                                   model="chatr-omni", preset="fast", seed="42", size="128x64")
    assert run(lab, **args).from_cache and len(lab.calls) == 3
    assert not run(lab, **args, prompt="conflict").success
    lab.output.unlink()
    assert run(lab, **args).success and lab.calls[-1][0] == "image_result" and len(lab.calls) == 4
    lab.output.write_bytes(b"existing")
    assert not run(lab, **args).success and lab.output.read_bytes() == b"existing"


def test_ordered_pose_edit_replay_from_snapshot(lab):
    args = edit(lab)
    lab.meta.update(preset="quality", pose_control_supported=True, pose_control_applied=True)
    lab.replies = {"image_submit": [503], "image_status": [failure("task_not_found")]}
    result = run(lab, **args, seed=0)
    assert result.success, result.error
    first, replay = lab.calls[0][1], lab.calls[2][1]
    assert first == replay and first["pose_control"] and first["seed"] == "0"
    assert base64.b64decode(first["images"][0]) == picture("blue")
    assert base64.b64decode(first["images"][1]).startswith(b"\x89PNG")
    assert result.seed == 42 and result.data["pose_control_applied"]
    assert result.data["pose_control_supported"] is True
    assert "base64" not in json.dumps(result.data)
    assert not run(lab, **{**args, "image_paths": list(reversed(args["image_paths"]))}, seed=0).success


def test_qwen_single_edit(lab):
    (lab.project / "a.webp").write_bytes(picture("red", "WEBP"))
    lab.meta.update(model="qwen-image-2.1")
    result = run(lab, image_path="a.webp", model="qwen-image-2.1", aspect_ratio="16:9")
    assert result.success and result.model == "qwen-image-2.1"
    payload = lab.calls[0][1]
    assert payload["size"] == "16:9" and len(payload["images"]) == 1 and "pose_control" not in payload


@pytest.mark.parametrize("evidence", [{}, {"pose_control_supported": True, "pose_control_applied": False}])
def test_pose_never_degrades(lab, evidence):
    lab.meta.update(preset="quality", **evidence)
    result = run(lab, **edit(lab))
    assert not result.success and "pose_control" in result.error and not lab.output.exists()


@pytest.mark.parametrize("change", ["digest", "size", "model", "seed", "mime", "duplicate", "truncated", "task"])
def test_corrupt_result_never_published(lab, change):
    if change == "digest":
        lab.meta["sha256"] = "0"*64
    elif change == "size":
        lab.meta["width"] = 2048
    elif change == "model":
        lab.meta["model"] = "other"
    elif change == "seed":
        lab.meta["seed_used"] = str(2**64)
    elif change == "mime":
        lab.content[0]["mimeType"] = "image/jpeg"
    elif change == "duplicate":
        lab.content *= 2
    elif change == "truncated":
        lab.meta["sha256"] = sha256(lab.png[:-12]).hexdigest()
        lab.content[0]["data"] = base64.b64encode(lab.png[:-12]).decode()
    else:
        lab.meta["task_id"] = "different"
    result = run(lab)
    assert not result.success and not result.artifacts and not lab.output.exists()


def test_lost_ack_queries_before_replaying(lab):
    lab.replies["image_submit"] = [503]
    result = run(lab)
    assert result.success
    assert [k for k, _ in lab.calls] == ["image_submit", "image_status", "image_result"]


def test_timeout_recovery(lab):
    lab.replies["image_status"] = [dict(state="submission_uncertain",
                                         status_detail={"next_action": "poll", "poll_after_seconds": 1})]
    first = run(lab, poll_timeout=.35)
    assert not first.success and first.data["error_code"] == "timeout"
    assert not run(lab, external_task_id="another").success
    second = run(lab)
    assert second.success and first.data["task_id"] == second.data["task_id"]
    assert [k for k, _ in lab.calls].count("image_submit") == 1


def test_inspect_and_confirmed_missing_do_not_submit_again(lab):
    lab.replies["image_status"] = [dict(state="submission_uncertain", status_detail={"next_action": "inspect"}),
                                   failure("task_not_found")]
    assert run(lab).data["error_code"] == "inspect_job"
    assert run(lab).data["error_code"] == "task_not_found"
    assert [k for k, _ in lab.calls].count("image_submit") == 1


def test_terminated_job(lab):
    lab.replies["image_status"] = [dict(state="failed", error_code="external_gpu_busy")]
    first = run(lab)
    assert not first.success and not run(lab).success and len(lab.calls) == 2
    assert first.data["state"] == "failed"


def test_concurrent_calls(lab):
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: run(lab), range(3)))
    assert all(r.success for r in results)
    assert len({r.data["task_id"] for r in results}) == 1 and len(lab.calls) == 3


def test_symlinks(lab):
    secret = lab.store / "private.png"
    secret.write_bytes(lab.png)
    (lab.project / "ref.png").symlink_to(secret)
    assert not run(lab, image_path="ref.png").success
    lab.output.symlink_to(secret)
    assert not run(lab).success
    lab.output.unlink()
    lab.output.parent.rmdir()
    lab.output.parent.symlink_to(lab.store)
    assert not run(lab).success
    assert not lab.methods and not (lab.store / "scene.png").exists()


@pytest.mark.parametrize("key", ["pose_control", "images", "preset", "model"])
def test_live_capability_restrictions(lab, key):
    schema = next(t for t in lab.catalog["tools"] if t["name"] == "image_submit")["inputSchema"]["properties"]
    del schema[key]
    assert not run(lab, **edit(lab)).success and not lab.calls


def test_invalid_config(lab, monkeypatch):
    for url in ["https://example.com/mcp", "http://8.8.8.8:80/mcp", "http://user@127.0.0.1:80/mcp"]:
        monkeypatch.setenv("COMFYBRIDGE_MCP_URL", url)
        assert not run(lab).success
    assert not lab.methods


def test_explicit_refusal_releases_slot(lab):
    lab.replies["image_submit"] = [failure("invalid_request")]
    result = run(lab)
    assert result.data["state"] == "failed" and result.data["error_code"] == "invalid_request"
    assert not run(lab).success and len(lab.calls) == 1
    assert run(lab, external_task_id="corrected").success


def test_queue_backoff_preserves_uuid(lab):
    lab.replies["image_submit"] = [failure("queue_full")]
    result = run(lab)
    assert result.success and lab.calls[0] == lab.calls[1]


def test_recover_after_interrupted_submit_and_deleted_input(lab, monkeypatch):
    args = edit(lab)
    lab.meta.update(preset="quality", pose_control_supported=True, pose_control_applied=True)
    call = client.Client.call

    def interrupt(self, name, *a):
        call(self, name, *a)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(client.Client, "call", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(lab, **args)
    (lab.project / "character.png").unlink()
    lab.replies["image_status"] = [failure("task_not_found")]
    assert run(lab, **args).success
    assert lab.calls[0] == lab.calls[2]


def test_recover_after_published_before_commit(lab, monkeypatch):
    publish = media.publish

    def interrupt(*args):
        publish(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(media, "publish", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(lab)
    assert run(lab).success and len(lab.calls) == 3


def test_output_created_in_flight_never_overwritten(lab, monkeypatch):
    publish = media.publish

    def compete(root, output, raw):
        output.write_bytes(b"private")
        publish(root, output, raw)

    monkeypatch.setattr(media, "publish", compete)
    assert run(lab).data["error_code"] == "output_conflict"
    assert lab.output.read_bytes() == b"private"


def test_disallow_animated_references(lab):
    frames = [Image.new("RGB", (64, 64), color) for color in ("red", "blue")]
    frames[0].save(lab.project / "animated.png", save_all=True, append_images=frames[1:])
    assert not run(lab, image_path="animated.png").success and not lab.calls
