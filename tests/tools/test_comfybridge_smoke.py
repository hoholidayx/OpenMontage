"""Contract checks only. This module never enables inference."""
import argparse
import json
import sys
from types import SimpleNamespace

import pytest
from jsonschema import Draft7Validator

from scripts import comfybridge_smoke as smoke
from tools.graphics.comfybridge_image import ComfyBridgeImage
from tools.video.comfybridge_video import ComfyBridgeVideo


def test_synthetic_fixture_contract(tmp_path):
    plan = smoke.fixture_plan()
    smoke.checkpoint.validate_artifact("scene_plan", plan)
    scenes = {s["id"]: s for s in plan["scenes"]}
    assert set(scenes) == set(smoke.IMAGES) | set(smoke.VIDEOS)
    for case, scene in scenes.items():
        kind, params = smoke.inputs(tmp_path, case)
        provider = ComfyBridgeImage if kind == "image" else ComfyBridgeVideo
        Draft7Validator(provider.input_schema).validate(params)
        assert params["preferred_tool"] == provider.name
        if kind == "video":
            _, count = smoke.video.timing(params)
            assert scene["end_seconds"] - scene["start_seconds"] == pytest.approx(count / 24)


def test_guide_is_synthetic_and_not_overwritten(tmp_path):
    project = tmp_path / "test"
    project.mkdir()
    smoke.depth_fixture(project)
    smoke.depth_fixture(project)
    fixture = project / smoke.DEPTH
    fixture.write_bytes(b"another image")
    with pytest.raises(SystemExit, match="Unexpected pose guide"):
        smoke.depth_fixture(project)
    assert fixture.read_bytes() == b"another image"


def test_smoke_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.setattr(smoke, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(smoke, "preflight", lambda: None)
    monkeypatch.setattr(sys, "argv", ["smoke", "bridge-test-lab", "fast"])
    with pytest.raises(SystemExit):
        smoke.main()
    assert not list(tmp_path.iterdir())


def test_input_must_match_synthetic_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(smoke, "PROJECTS_DIR", tmp_path)
    args = SimpleNamespace(project="bridge-test-lab", case="first", wait=2)
    project = smoke.checkpoint.init_project(args.project, title="test", pipeline_type=smoke.PIPELINE,
                                           pipeline_dir=tmp_path)
    (project / smoke.BALL).write_bytes(b"unrelated image")
    monkeypatch.setattr(smoke.registry, "get", lambda *_: pytest.fail("must not submit"))
    with pytest.raises(SystemExit):
        smoke.run_case(project, args, argparse.ArgumentParser())
    assert json.loads((project / "checkpoint_assets.json").read_text())["status"] == "in_progress"
