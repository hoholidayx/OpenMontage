"""Durable video requests. A Bridge video task ID is NOT the local request UUID."""
from __future__ import annotations

import base64
from contextlib import closing
import json
import os
import sqlite3
import time
import uuid

from . import media, mp4, video
from .client import BridgeError, Rejected, code
from .jobs import RETRY, slot
from .video_client import VideoClient


def _save(db, job, stage):
    job["stage"] = stage
    db.execute("UPDATE videos SET stage=?,job=? WHERE id=?",
               (stage, json.dumps(job), job["request_id"]))


def _available(db, key):
    if db.execute("SELECT 1 FROM videos WHERE stage IN ('recover','poll') AND id!=?", (key,)).fetchone():
        raise BridgeError("resume_active_video_first")


def _load(db, config, root, output, refs, request, operation):
    db.execute("""CREATE TABLE IF NOT EXISTS videos(
        id TEXT PRIMARY KEY, project TEXT, operation TEXT, stage TEXT, job TEXT,
        UNIQUE(project, operation))""")
    project = output.relative_to(root).parts[0]
    row = db.execute("SELECT job FROM videos WHERE project=? AND operation=?",
                     (project, operation)).fetchone()
    if row:
        job = json.loads(row[0])
        if job["request"] != request:
            raise BridgeError("request_conflict")
        return job

    key = str(uuid.uuid4())
    _available(db, key)
    mp4.check_destination(root, output)
    raw = media.references(root, refs, video=True)
    folder = config.state / "inputs" / key
    folder.mkdir(parents=True, mode=0o700)
    for i, data in enumerate(raw):
        with (folder / f"{i}.png").open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    job = dict(request_id=key, request=request, hashes=list(map(media.sha, raw)),
               stage="discover", info={}, attempts=0)
    db.execute("INSERT INTO videos VALUES(?,?,?,?,?)",
               (key, project, operation, job["stage"], json.dumps(job)))
    return job


def _payload(job, config):
    req = job["request"]
    payload = dict(req["args"])
    for i, role in enumerate(req["roles"]):
        data = (config.state / "inputs" / job["request_id"] / f"{i}.png").read_bytes()
        if media.sha(data) != job["hashes"][i]:
            raise BridgeError("snapshot_mismatch")
        encoded = base64.b64encode(data).decode("ascii")
        if role == "reference_images":
            payload.setdefault(role, []).append(encoded)
        else:
            payload[role] = encoded
    return payload


def _observe(db, job, receipt):
    fresh = job["stage"] == "recover"
    video.bind(job, receipt)
    if fresh:
        # Once identified, even a malformed progress report must never lead to replay.
        _save(db, job, "poll")
    video.observe(job, receipt)
    state = receipt["state"]
    detail = receipt.get("status_detail") or {}
    if state in ("failed", "cancelled", "expired"):
        job["failure"] = code(receipt.get("error_code"), state)
        _save(db, job, "failed")
        raise BridgeError(job["failure"])
    if detail.get("next_action") in ("inspect", "stop"):
        _save(db, job, "poll")
        raise BridgeError("inspect_job")
    if state == "completed" and not fresh:
        if "actual_resolution" not in job["info"]:
            raise BridgeError("missing_resolution")
        _save(db, job, "result")
        return
    # Fresh and recovered receipts can lack timing. Poll once even if done.
    delay = detail.get("poll_after_seconds")
    default = 0 if fresh else 2
    job["due"] = time.time() + (max(.2, delay) if isinstance(delay, (int, float)) else default)
    _save(db, job, "poll")


def _step(db, job, client, config, root, output, deadline):
    stage, key = job["stage"], job["request_id"]
    if stage == "failed":
        raise BridgeError(job["failure"])
    if stage == "discover":
        job["workflow"] = video.resolve(job["request"], client.capabilities())
        _save(db, job, "submit")
    elif stage == "submit":
        _available(db, key)
        mp4.check_destination(root, output)
        payload = _payload(job, config)
        client.connect()
        job["attempts"] += 1
        _save(db, job, "recover")
        try:
            receipt = client.submit(key, payload)
        except BridgeError as exc:
            if not isinstance(exc, Rejected) and str(exc) != "request_too_large":
                raise  # Uncertain delivery. Stay in recover until lookup succeeds.
            if str(exc) in RETRY:
                _save(db, job, "submit")
            else:
                job["failure"] = str(exc)
                if hasattr(exc, "suggestion"):
                    job["info"]["suggested_resolution"] = exc.suggestion
                _save(db, job, "failed")
            raise
        _observe(db, job, receipt)
    elif stage == "recover":
        receipt = client.lookup(key)
        if receipt is None:
            if job["attempts"] >= 4:
                raise BridgeError("inspect_job")
            _save(db, job, "submit")
            raise BridgeError("retry_same_key")
        _observe(db, job, receipt)
    elif stage == "poll":
        delay = job.get("due", 0) - time.time()
        if delay > 0:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            return
        _observe(db, job, client.status(job["task_id"]))
    elif stage == "result":
        job["metadata"] = client.result(job["task_id"])
        _save(db, job, "download")
    elif stage in ("download", "completed"):
        measured, cached = mp4.publish(root, output, job, client, deadline)
        job["info"].update(measured)
        _save(db, job, "completed")
        return cached
    else:
        raise BridgeError("invalid_job_stage")


def _drive(db, job, client, config, root, output, deadline):
    retries = 0
    while time.monotonic() < deadline:
        try:
            cached = _step(db, job, client, config, root, output, deadline)
            if cached is not None:
                return cached
            retries = 0
        except BridgeError as exc:
            if job["stage"] == "failed":
                raise
            reason = str(exc)
            if reason in ("task_not_found", "result_expired") and job["stage"] in ("poll", "result"):
                job["failure"] = reason
                _save(db, job, "failed")
                raise
            if reason not in RETRY | {"retry_same_key", "result_not_ready"} or retries >= 4:
                raise
            time.sleep(max(0, min(.5 * 2**retries, deadline - time.monotonic())))
            retries += 1
    raise BridgeError("timeout")


def run(config, projects, inputs):
    args, mode, pairs = video.normalize(config, inputs)
    root = projects.resolve()
    output, refs = media.paths(root, {**inputs, "image_paths": [path for _, path in pairs]}, video=True)
    request = dict(endpoint=config.url, output=str(output), args=args, mode=mode,
                   roles=[role for role, _ in pairs], paths=list(map(str, refs)))
    operation = ("id:" + inputs["external_task_id"] if "external_task_id" in inputs
                 else "file:" + str(output))
    deadline = time.monotonic() + inputs.get("poll_timeout", 900)
    config.state.mkdir(mode=0o700, exist_ok=True)
    with slot(config.state, deadline, "video"), closing(sqlite3.connect(
        config.state / "tasks.sqlite", isolation_level=None, timeout=5
    )) as db, closing(VideoClient(config, deadline, discovery_only=False)) as client:
        db.execute("PRAGMA synchronous=FULL")
        job = _load(db, config, root, output, refs, request, operation)
        public = dict(provider="comfybridge", model=args["model"], input_mode=mode,
                      roles=request["roles"], external_task_id=inputs.get("external_task_id"),
                      request_id=job["request_id"])
        if "duration" in args:
            public["requested_duration"] = args["duration"]
        try:
            cached = _drive(db, job, client, config, root, output, deadline)
        except (BridgeError, OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError) as exc:
            reason = str(exc) if isinstance(exc, BridgeError) else "storage_or_protocol_error"
            public.update(error_code=reason)
        else:
            public.update(output=str(output), from_cache=cached, **job["metadata"])
        return dict(public, state=job["stage"], task_id=job.get("task_id"), workflow=job.get("workflow"),
                    version=job.get("version"), **job["info"])
