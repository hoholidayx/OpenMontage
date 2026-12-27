"""Crash-safe single-slot image jobs, resumed by repeating the same tool call."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import json
import math
import os
import sqlite3
import time
import uuid

from . import image, media
from .client import BridgeError, Client, Rejected, code

RETRY = {"transport_error", "queue_full", "worker_unavailable", "backend_unavailable", "external_gpu_busy"}
ACTIVE = ("checking", "poll")
WAITING = {"pending", "submitting", "queued", "running", "submission_uncertain"}


@contextmanager
def slot(state, deadline, kind="image"):
    import fcntl

    with (state / f"{kind}s.lock").open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BridgeError(f"{kind}_slot_busy")
                time.sleep(.1)
        yield


def _save(db, job, phase):
    job["phase"] = phase
    db.execute("UPDATE images SET phase=?, job=? WHERE id=?",
               (phase, json.dumps(job), job["task_id"]))


def _load(db, config, root, output, refs, args, inputs):
    db.execute("""CREATE TABLE IF NOT EXISTS images(
        id TEXT PRIMARY KEY, project TEXT, operation TEXT, phase TEXT, job TEXT,
        UNIQUE(project, operation))""")
    project = output.relative_to(root).parts[0]
    operation = ("id:" + inputs["external_task_id"] if "external_task_id" in inputs
                 else "file:" + str(output))
    request = dict(endpoint=config.url, output=str(output), paths=list(map(str, refs)), args=args)
    row = db.execute("SELECT job FROM images WHERE project=? AND operation=?",
                     (project, operation)).fetchone()
    if row:
        job = json.loads(row[0])
        if job["request"] != request:
            raise BridgeError("request_conflict")
        return job
    if media.existing(root, output) is not None:
        raise BridgeError("output_conflict")
    if db.execute("SELECT 1 FROM images WHERE phase IN ('checking','poll')").fetchone():
        raise BridgeError("resume_active_job_first")
    raw = media.references(root, refs)
    task_id = str(uuid.uuid4())
    if raw:
        folder = config.state / "inputs" / task_id
        folder.mkdir(parents=True, mode=0o700)
        for i, data in enumerate(raw):
            with (folder / f"{i}.png").open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
    job = dict(task_id=task_id, phase="prepared", request=request, hashes=list(map(media.sha, raw)),
               pose={}, timing={})
    db.execute("INSERT INTO images VALUES(?,?,?,?,?)",
               (task_id, project, operation, job["phase"], json.dumps(job)))
    return job


def _payload(job, state):
    args = dict(job["request"]["args"])
    images = []
    for i, digest in enumerate(job["hashes"]):
        data = (state / "inputs" / job["task_id"] / f"{i}.png").read_bytes()
        if media.sha(data) != digest:
            raise BridgeError("snapshot_mismatch")
        images.append(base64.b64encode(data).decode("ascii"))
    if images:
        args["images"] = images
    return args


def _observe(db, job, data):
    first = job["phase"] == "checking"
    state = data.get("state")
    detail = data.get("status_detail") or {}
    for key in ("pose_control_supported", "pose_control_applied"):
        if type(data.get(key)) is bool:
            job["pose"][key] = data[key]
    if data.get("pose_control_reason"):
        job["pose"]["pose_control_reason"] = code(data["pose_control_reason"])
    timing = detail.get("timing") or {}
    for key in ("queued_seconds", "running_seconds", "elapsed_seconds"):
        value = timing.get(key)
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            job["timing"][key] = value
    if state in ("failed", "cancelled", "expired"):
        job["failure"] = code(data.get("error_code"), state)
        _save(db, job, "failed")
        raise BridgeError(job["failure"])
    if state == "completed":
        _save(db, job, "fetch")
        return 0
    # A receipt establishes acceptance, even when the worker cannot confirm progress.
    seconds = detail.get("poll_after_seconds")
    delay = max(.2, seconds) if isinstance(seconds, (float, int)) else (0 if first else 2)
    job["poll_after"] = time.time() + delay
    _save(db, job, "poll")
    if state not in WAITING or detail.get("next_action") in ("inspect", "stop"):
        raise BridgeError("inspect_job")
    return delay


def _step(db, job, client, config, root, output):
    phase, task_id = job["phase"], job["task_id"]
    args = job["request"]["args"]
    if phase == "failed":
        raise BridgeError(job["failure"])
    if phase == "prepared":
        if db.execute("SELECT 1 FROM images WHERE phase IN ('checking','poll') AND id!=?",
                      (task_id,)).fetchone():
            raise BridgeError("resume_active_job_first")
        image.validate(client.catalog(), args, len(job["hashes"]))
        payload = _payload(job, config.state)
        # Any crash beyond this point must check status before replaying.
        _save(db, job, "checking")
        try:
            data, _ = client.call("image_submit", task_id, payload)
        except Rejected as exc:
            # The server explicitly refused admission. No GPU slot is occupied.
            if str(exc) in RETRY:
                _save(db, job, "prepared")
            else:
                job["failure"] = str(exc)
                _save(db, job, "failed")
            raise
        return _observe(db, job, data)
    if phase in ACTIVE:
        delay = job.get("poll_after", 0) - time.time()
        if delay > 0:
            return delay
        data, _ = client.call("image_status", task_id)
        return _observe(db, job, data)
    if phase in ("verified", "completed"):
        current = media.existing(root, output)
        if current is not None:
            if current != job["result"]["sha256"]:
                raise BridgeError("output_conflict")
            _save(db, job, "completed")
            return None
    # A missing published file is restored from the same remote result, never regenerated.
    data, content = client.call("image_result", task_id)
    raw, result = image.verify(args, data, content, job["pose"], bool(job["hashes"]))
    if "result" in job and job["result"] != result:
        raise BridgeError("result_changed")
    job["result"] = result
    _save(db, job, "verified")
    media.publish(root, output, raw)
    _save(db, job, "completed")
    return None


def _drive(db, job, client, config, root, output, deadline):
    retries = 0
    while time.monotonic() < deadline:
        try:
            wait = _step(db, job, client, config, root, output)
            if wait is None:
                return
            retries = 0
        except BridgeError as exc:
            reason = str(exc)
            if job["phase"] == "failed":
                raise
            if reason == "task_not_found" and job["phase"] == "checking":
                _save(db, job, "prepared")
            elif reason in ("task_not_found", "result_expired") and job["phase"] in ("poll", "fetch"):
                job["failure"] = reason
                _save(db, job, "failed")
                raise
            elif reason == "result_not_ready" and job["phase"] == "fetch":
                _save(db, job, "poll")
            elif reason not in RETRY or retries >= 4:
                raise
            retries += 1
            wait = min(8, .5 * 2 ** (retries - 1))
        if wait > 0:
            time.sleep(max(0, min(wait, deadline - time.monotonic())))
    raise BridgeError("timeout")


def run(config, projects, inputs):
    root = projects.resolve()
    output, refs = media.paths(root, inputs)
    args = image.normalize(config, inputs, len(refs))
    deadline = time.monotonic() + inputs.get("poll_timeout", 600)
    with slot(config.state, deadline), closing(sqlite3.connect(
        config.state / "tasks.sqlite", isolation_level=None, timeout=5
    )) as db, closing(Client(config, deadline, discovery_only=False)) as client:
        db.execute("PRAGMA synchronous=FULL")
        job = _load(db, config, root, output, refs, args, inputs)
        cached = job["phase"] == "completed" and media.existing(root, output) is not None
        public = dict(task_id=job["task_id"], reference_count=len(refs),
                      external_task_id=inputs.get("external_task_id"))
        try:
            _drive(db, job, client, config, root, output, deadline)
        except (BridgeError, OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError) as exc:
            reason = str(exc) if isinstance(exc, BridgeError) else "storage_or_protocol_error"
            return dict(public, state=job["phase"], error_code=reason, **job["pose"], **job["timing"])
        if job["result"]["pose_control_applied"]:
            # image.verify requires both flags, including on older persisted receipts.
            public["pose_control_supported"] = True
        return dict(public, state="completed", output=str(output), from_cache=cached,
                    provider="comfybridge", **job["result"], **job["timing"])
