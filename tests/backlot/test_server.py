"""Server/API tests for Backlot.

These cover the deterministic eval surface in internal/evals/BACKLOT_EVAL_PLAN.md:
API shape, path safety, media/thumb serving, range requests, and loose
performance budgets.
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backlot import server as server_mod
from backlot import state as state_mod


@pytest.fixture
def projects_root(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr(state_mod, "PROJECTS_DIR", root)
    monkeypatch.setattr(server_mod, "PROJECTS_DIR", root)
    monkeypatch.setattr(server_mod, "_summary_cache", {})
    monkeypatch.setattr(server_mod, "_PROJECTS_ROOT_STR", __import__("os").path.normcase(str(root.resolve())))
    monkeypatch.setattr(server_mod, "THUMB_CACHE_DIR", tmp_path / "thumbs")
    return root


@pytest.fixture
def client(projects_root, monkeypatch):
    async def no_watch():
        return None

    monkeypatch.setattr(server_mod, "_watch_projects", no_watch)
    with TestClient(server_mod.create_app(), base_url="http://127.0.0.1:4750") as c:
        yield c


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_project(root: Path, project_id: str = "film") -> Path:
    project = root / project_id
    (project / "artifacts").mkdir(parents=True)
    (project / "assets" / "images").mkdir(parents=True)
    (project / "assets" / "video").mkdir(parents=True)
    (project / "renders").mkdir(parents=True)
    _write_json(
        project / "project.json",
        {
            "project_id": project_id,
            "title": "Film",
            "pipeline_type": "cinematic",
            "created_at": "2026-07-02T00:00:00Z",
        },
    )
    _write_json(
        project / "checkpoint_script.json",
        {
            "version": "1.0",
            "project_id": project_id,
            "pipeline_type": "cinematic",
            "stage": "script",
            "status": "awaiting_human",
            "timestamp": "2026-07-02T00:01:00Z",
            "artifacts": {},
        },
    )
    return project


def _write_png(path: Path, color: tuple[int, int, int] = (200, 40, 80)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (24, 16), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    path.write_bytes(buf.getvalue())


class TestBacklotServerApi:
    def test_health(self, client):
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"ok": True, "app": "backlot"}

    def test_projects_shape_and_state(self, client, projects_root):
        _make_project(projects_root, "film")

        projects = client.get("/api/projects")
        assert projects.status_code == 200
        body = projects.json()
        assert len(body) == 1
        assert body[0]["project_id"] == "film"
        assert body[0]["awaiting_human"] is True
        assert "stage_states" in body[0]

        state = client.get("/api/project/film/state")
        assert state.status_code == 200
        state_body = state.json()
        assert state_body["project_id"] == "film"
        assert state_body["title"] == "Film"
        assert state_body["stages"]

    @pytest.mark.parametrize(
        ("url", "status"),
        [
            ("/api/project/../state", 404),
            ("/api/project/C:/state", 400),
            ("/api/project/nope/state", 404),
        ],
    )
    def test_project_id_rejects_bad_or_unknown_ids(self, client, url, status):
        response = client.get(url)
        assert response.status_code == status

    def test_media_rejects_path_traversal(self, client, projects_root):
        _make_project(projects_root, "film")
        response = client.get("/media/film/%2E%2E/project.json")
        assert response.status_code == 403

    def test_media_serves_range_requests(self, client, projects_root):
        project = _make_project(projects_root, "film")
        media = project / "renders" / "final.mp4"
        media.write_bytes(b"0123456789")

        response = client.get("/media/film/renders/final.mp4", headers={"Range": "bytes=2-5"})

        assert response.status_code == 206
        assert response.content == b"2345"
        assert response.headers["content-range"].startswith("bytes 2-5/10")

    def test_thumb_downscales_image_and_passes_through_non_media(self, client, projects_root):
        project = _make_project(projects_root, "film")
        _write_png(project / "assets" / "images" / "sc1.png")
        text = project / "artifacts" / "note.txt"
        text.write_text("hello", encoding="utf-8")

        image = client.get("/thumb/film/assets/images/sc1.png?w=320")
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/jpeg"
        assert image.content.startswith(b"\xff\xd8")

        passthrough = client.get("/thumb/film/artifacts/note.txt")
        assert passthrough.status_code == 200
        assert passthrough.content == b"hello"


class TestBacklotHostValidation:
    @pytest.mark.parametrize(
        "host",
        ["127.0.0.1", "127.0.0.1:4750", "127.0.0.1:8080", "localhost", "localhost:4750"],
    )
    def test_accepts_local_hosts(self, client, host):
        response = client.get("/api/health", headers={"Host": host})
        assert response.status_code == 200
        assert response.json() == {"ok": True, "app": "backlot"}

    @pytest.mark.parametrize(
        "host",
        ["attacker.example", "attacker.example:4750", "127.0.0.1.attacker.example", "evil.localhost"],
    )
    def test_rejects_foreign_hosts(self, client, host):
        response = client.get("/api/health", headers={"Host": host})
        assert response.status_code == 400
        assert response.text == "Invalid host header"

    @pytest.mark.parametrize(
        "url",
        [
            "/",
            "/p/film",
            "/ui/board.js",
            "/api/projects",
            "/api/project/film/state",
            "/api/project/film/events",
            "/api/library/events",
            "/media/film/artifacts/note.txt",
            "/thumb/film/assets/images/sc1.png",
        ],
    )
    def test_rejects_foreign_host_across_routes(self, client, projects_root, url):
        project = _make_project(projects_root, "film")
        (project / "artifacts" / "note.txt").write_text("private", encoding="utf-8")
        _write_png(project / "assets" / "images" / "sc1.png")

        response = client.get(url, headers={"Host": "attacker.example:4750"})

        assert response.status_code == 400
        assert response.text == "Invalid host header"

    def test_forwarded_host_does_not_bypass_validation(self, client):
        response = client.get(
            "/api/health",
            headers={"Host": "attacker.example", "X-Forwarded-Host": "localhost"},
        )
        assert response.status_code == 400


class TestBacklotPerformanceBudgets:
    def test_projects_and_state_stay_within_loose_budgets(self, client, projects_root):
        for i in range(25):
            project = _make_project(projects_root, f"film-{i:02d}")
            _write_json(
                project / "artifacts" / "scene_plan.json",
                {"version": "1.0", "scenes": [{"id": "sc1", "start_seconds": 0, "end_seconds": 1}]},
            )

        t0 = time.perf_counter()
        cold = client.get("/api/projects")
        cold_s = time.perf_counter() - t0
        assert cold.status_code == 200
        assert cold_s < 2.0

        t1 = time.perf_counter()
        warm = client.get("/api/projects")
        warm_s = time.perf_counter() - t1
        assert warm.status_code == 200
        assert warm_s < 0.150

        t2 = time.perf_counter()
        state = client.get("/api/project/film-00/state")
        state_s = time.perf_counter() - t2
        assert state.status_code == 200
        assert state_s < 0.400

    def test_image_thumb_generation_stays_within_budget(self, client, projects_root):
        project = _make_project(projects_root, "film")
        _write_png(project / "assets" / "images" / "sc1.png")

        t0 = time.perf_counter()
        response = client.get("/thumb/film/assets/images/sc1.png?w=640")
        elapsed = time.perf_counter() - t0

        assert response.status_code == 200
        assert elapsed < 1.5


class TestFindingsFixes:
    """Regression tests for dogfood findings F-03 (thumb video fallback)."""

    def test_short_clip_poster(self, client, projects_root):
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg required for real poster extraction")
        clip = _make_project(projects_root, "short") / "assets/video/clip.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=24",
                        "-frames:v", "5", "-c:v", "mpeg4", str(clip)], check=True)
        poster = client.get("/thumb/short/assets/video/clip.mp4")
        assert poster.status_code == 200
        assert poster.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(poster.content)) as img:
            assert img.format == "JPEG"
            assert img.getpixel((0, 0))[0] > 200

    def test_thumb_never_serves_raw_video_bytes(self, client, projects_root):
        p = _make_project(projects_root, "vid")
        fake_video = p / "renders" / "final.mp4"
        fake_video.parent.mkdir(parents=True, exist_ok=True)
        # Not a real video: ffmpeg poster extraction will fail.
        fake_video.write_bytes(b"\x00" * 4096)
        res = client.get("/thumb/vid/renders/final.mp4")
        assert res.status_code == 404  # never the raw video bytes (F-03)


@pytest.mark.parametrize("bind", [None, "0.0.0.0", "192.168.31.250"])
def test_foreground_bind(monkeypatch, bind):
    import uvicorn
    from backlot import __main__ as cli

    monkeypatch.delenv("BACKLOT_HOST", raising=False)
    if bind:
        monkeypatch.setenv("BACKLOT_HOST", bind)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: pytest.fail(url))
    assert cli.main(["serve", "--port", "4751"]) == 0
    assert calls[0]["host"] == (bind or "127.0.0.1")
    assert calls[0]["port"] == 4751


def test_local_open(monkeypatch):
    from backlot import __main__ as cli

    urls = []
    monkeypatch.setenv("BACKLOT_PORT", "4751")
    monkeypatch.setattr(cli, "_server_alive", lambda port: True)
    monkeypatch.setattr(cli.webbrowser, "open", urls.append)
    assert cli.main(["open", "film"]) == 0
    assert urls == ["http://127.0.0.1:4751/p/film"]


def test_explicit_hosts_extend_loopback_only(monkeypatch, projects_root):
    monkeypatch.delenv("BACKLOT_ALLOWED_HOSTS", raising=False)
    with TestClient(server_mod.create_app()) as c:
        assert c.get("/", headers={"Host": "192.168.31.250"}).status_code == 400
    monkeypatch.setenv("BACKLOT_ALLOWED_HOSTS", " 192.168.31.250, OpenMontage.home.arpa, ")
    with TestClient(server_mod.create_app()) as c:
        for host in ("127.0.0.1", "localhost", "192.168.31.250:4750", "openmontage.home.arpa"):
            assert c.get("/", headers={"Host": host}).status_code == 200
        for host in ("192.168.31.251", "openmontage.home.arpa.evil", "www.openmontage.home.arpa"):
            assert c.get("/", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("value", ["*", "ok,*.home.arpa", "host:80", "https://bad", "a b"])
def test_invalid_allowlist_fails_closed(monkeypatch, value):
    monkeypatch.setenv("BACKLOT_ALLOWED_HOSTS", value)
    with pytest.raises(ValueError, match="BACKLOT_ALLOWED_HOSTS"):
        server_mod.create_app()


def test_external_project_is_invisible(client, projects_root):
    outside = _make_project(projects_root.parent, "outside")
    (projects_root / "linked").symlink_to(outside, target_is_directory=True)
    assert client.get("/api/projects").json() == []
    for url in ("/api/project/linked/state", "/api/project/linked/events",
                "/media/linked/project.json", "/thumb/linked/project.json"):
        assert client.get(url).status_code == 403


def test_nested_links_cannot_leak_files_or_metadata(client, projects_root):
    film = _make_project(projects_root)
    private = projects_root.parent / "private"
    _write_json(private / "secret.json", {"title": "do-not-expose", "series": "do-not-expose"})
    _write_png(private / "secret.png")
    (film / "project.json").unlink()
    for name in ("project.json", "events.jsonl", "checkpoint_assets.json", "artifacts/script.json"):
        (film / name).symlink_to(private / "secret.json")
    (film / "snapshots").symlink_to(private, target_is_directory=True)
    (film / "renders" / "bad.mp4").symlink_to(private / "secret.json")
    (film / "loop").symlink_to("loop")
    for url in ("/api/projects", "/api/project/film/state"):
        result = client.get(url)
        assert result.status_code == 200
        assert "do-not-expose" not in result.text
        assert "secret.png" not in result.text
        assert "bad.mp4" not in result.text
    for endpoint in ("media", "thumb"):
        for name in ("snapshots/secret.png", "renders/bad.mp4", "loop", "%2e%2e/private"):
            assert client.get(f"/{endpoint}/film/{name}").status_code == 403


@pytest.mark.asyncio
async def test_project_sse_filters_changes_and_releases_queue(projects_root):
    import asyncio
    from unittest.mock import AsyncMock

    _make_project(projects_root)
    endpoint = next(r.endpoint for r in server_mod.create_app().routes
                    if r.path == "/api/project/{project_id}/events")
    response = await endpoint("film", AsyncMock(is_disconnected=AsyncMock(return_value=False)))
    assert response.headers["x-accel-buffering"] == "no"
    stream = response.body_iterator
    try:
        assert '"type": "hello"' in await anext(stream)
        server_mod.hub.publish("other")
        server_mod.hub.publish("film")
        event = await asyncio.wait_for(anext(stream), 1)
        assert json.loads(event.removeprefix("data: ")) == {"type": "change", "project_id": "film"}
    finally:
        await stream.aclose()
    assert not server_mod.hub._subscribers


def test_range_suffix_and_unsatisfiable(client, projects_root):
    (_make_project(projects_root) / "renders" / "clip.mp4").write_bytes(b"abcdefghij")
    url = "/media/film/renders/clip.mp4"
    result = client.get(url, headers={"Range": "bytes=-3"})
    assert (result.status_code, result.content) == (206, b"hij")
    assert client.get(url, headers={"Range": "bytes=10-"}).status_code == 416
