"""Resumable NAS-local speech jobs. No worker, agent session or network retries."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

from . import audio, studio
from .request import call_key, make_plan, segment_text
from .studio import SpeechError


@contextmanager
def _lock(path, deadline):
    # Local POSIX locks are released by the kernel on process/container exit.
    import fcntl

    with path.open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SpeechError("Speech busy. Resume with identical inputs.", "pending")
                time.sleep(.1)
        yield


def _open(db):
    # Retain the v0.1.2 tables, unique key and private WAV paths for in-place upgrades.
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS tasks(
            id TEXT PRIMARY KEY, bot TEXT, session TEXT, file TEXT, entry TEXT, call TEXT,
            service TEXT, plan TEXT, data TEXT NOT NULL, owner TEXT, lease INTEGER DEFAULT 0,
            waiting INTEGER DEFAULT 0, UNIQUE(bot,session,file,entry,call));
        CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, wav BLOB NOT NULL);
    """)


def _load(db, root, backend, args, output, request_id):
    key = call_key(backend, args, request_id)
    identity = ("openmontage", "openmontage", str(output), "tts", key)
    row = db.execute("SELECT data,plan FROM tasks WHERE bot=? AND session=? AND file=? "
                     "AND entry=? AND call=?", identity).fetchone()
    if row:
        task = json.loads(row[0])
        plan = json.loads(row[1]) if row[1] else make_plan(backend, args, task["seed"])
        if plan["url"] != backend["baseURL"] + "/audio/speech":
            raise SpeechError("Stored Studio endpoint mismatch.")
        return task, plan

    plan = make_plan(backend, args)
    job_id = str(uuid.uuid4())
    speed = args.get("speed", 1)
    now = int(time.time() * 1000)
    task = dict(id=job_id, sessionId=identity[1], sessionFile=str(output), originEntryId="tts",
                toolCallId=key, backend="studio", voice=args["voice"],
                revision=backend["voices"][args["voice"]]["revision"],
                seed=plan["segments"][0]["params"]["seed"], speed=speed,
                speedMode="original" if speed == 1 else "local", service=backend["baseURL"].removesuffix("/v1"),
                file=str(root / "originals" / f"{job_id}.wav"), sync=True, stage="lookup",
                state="queued", sent=False, count=len(plan["segments"]), index=0, hits=0,
                created=now, due=now, since=now, queued=0, running=0)
    db.execute("INSERT INTO tasks(id,bot,session,file,entry,call,service,plan,data) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (job_id, *identity, task["service"], json.dumps(plan), json.dumps(task)))
    return task, plan


def _save(db, task):
    db.execute("UPDATE tasks SET data=?,plan=CASE WHEN ? THEN NULL ELSE plan END WHERE id=?",
               (json.dumps(task), "finished" in task, task["id"]))


def _cached(db, part):
    row = db.execute("SELECT wav FROM cache WHERE key=?", (part["key"],)).fetchone()
    if row:
        try:
            return audio.decode(row[0], part["params"]["max_tokens"])
        except ValueError:
            pass
    return None


def _ensure_segment(db, task, part, body, base_url):
    if _cached(db, part):
        if not task["sent"]:
            task["hits"] += 1
        return
    if task["sent"]:
        raise SpeechError("Previous POST interrupted without a verified segment.", "uncertain")
    studio.ensure_ready(base_url)
    task.update(state="running", stage="segment", sent=True)
    _save(db, task)  # Durable before POST. Never replay if its outcome is unknown.
    wav = studio.synthesize(base_url, body)
    try:
        audio.decode(wav, part["params"]["max_tokens"])
    except ValueError:
        raise SpeechError("Invalid, silent or possibly truncated Studio WAV.", "uncertain") from None
    db.execute("INSERT OR REPLACE INTO cache(key,wav) VALUES(?,?)", (part["key"], wav))


def _parts(db, plan):
    for i, (part, text) in enumerate(zip(plan["segments"], segment_text(plan))):
        clip = _cached(db, part)
        if not clip:
            raise SpeechError("Missing verified speech segment.", "uncertain")
        pause = i + 1 < len(plan["segments"]) and re.search(r"[\r\n]\s*$", text)
        yield clip, pause


def _generate(db, task, plan, backend, root, original, deadline):
    for index, (part, text) in enumerate(zip(plan["segments"], segment_text(plan))):
        if index < task["index"]:
            continue
        if time.monotonic() >= deadline:
            raise SpeechError("Resume with identical inputs.", "pending")
        if _cached(db, part):
            task["hits"] += int(not task["sent"])
        else:
            # Only a cache miss competes for Studio. Recheck after acquiring the slot.
            with _lock(root / "studio.lock", deadline):
                body = dict(plan["body"], input=text, **part["params"])
                _ensure_segment(db, task, part, body, backend["baseURL"])
        task.update(sent=False, index=index + 1, state="queued", stage="lookup")
        _save(db, task)
    task["stage"] = "assemble"
    wav = audio.assemble(_parts(db, plan), task["speed"])
    metadata = audio.decode(wav).metadata
    audio.publish(original, wav)
    task.update(state="completed", stage="notify", finished=int(time.time() * 1000),
                metadata=metadata, sha256=hashlib.sha256(wav).hexdigest(),
                parameters=[s["params"] for s in plan["segments"]])
    _save(db, task)


def _result(task, backend):
    return dict(job_id=task["id"], state=task["state"], voice=task["voice"],
                voice_revision=task["revision"], model=backend["model"], seed=task["seed"],
                speed=task["speed"], speed_mode=task["speedMode"], segments=task["count"],
                completed_segments=task["index"], cache_hits=task["hits"])


def run(root: Path, backend, args, output: Path, request_id):
    deadline = time.monotonic() + 870
    lock = hashlib.sha256(str(output).encode()).hexdigest()
    with _lock(root / (lock + ".lock"), deadline), closing(
        sqlite3.connect(root / "tasks.sqlite", timeout=10, isolation_level=None)
    ) as db:
        _open(db)
        task, plan = _load(db, root, backend, args, output, request_id)
        original = root / "originals" / f"{uuid.UUID(task['id'])}.wav"
        completed = task["state"] == "completed"
        if task["state"] in ("uncertain", "failed", "cancelled"):
            return dict(_result(task, backend), error=task.get("error", task["state"]))
        try:
            if not completed:
                _generate(db, task, plan, backend, root, original, deadline)
            wav = original.read_bytes()
            meta = audio.decode(wav).metadata
            if meta != task["metadata"] or (
                task.get("sha256") and hashlib.sha256(wav).hexdigest() != task["sha256"]
            ):
                raise ValueError
            audio.publish(output, wav)
        except SpeechError as exc:
            if exc.state != "pending":
                task.update(state=exc.state, error=str(exc), stage="notify", finished=int(time.time() * 1000))
                _save(db, task)
            return dict(_result(task, backend), state=exc.state, error=str(exc))
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            state = "uncertain" if task["sent"] else "blocked"
            return dict(_result(task, backend), state=state,
                        error="Check speech storage, WAV and FFmpeg. Resume with identical inputs.")
        params = {k: plan["body"][k] for k in
                  ("temperature", "top_p", "top_k", "stream", "cfg_scale", "instruct") if k in plan["body"]}
        params["segments"] = task.get("parameters") or [s["params"] for s in plan["segments"]]
        return dict(_result(task, backend), cached=completed or task["hits"] == task["count"],
                    sample_rate=meta["sample_rate"], channels=meta["channels"],
                    audio_duration_seconds=meta["duration_seconds"], parameters=params)
