"""Bounded streaming, integrity checks and project-local atomic MP4 publication."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
import os
import stat
import subprocess
import time
import uuid

from .client import BridgeError
from .media import parent


def _inspect(fd, info, deadline):
    def run(argv):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BridgeError("timeout")
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            return subprocess.run(argv, pass_fds=(fd,), capture_output=True, stdin=subprocess.DEVNULL,
                                  check=True, timeout=min(120, remaining)).stdout
        except subprocess.TimeoutExpired:
            raise BridgeError("timeout") from None
        except subprocess.CalledProcessError:
            raise BridgeError("invalid_mp4") from None

    source = ["-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-i", f"/dev/fd/{fd}"]
    fields = "codec_type,width,height,avg_frame_rate,nb_read_frames,duration,sample_rate,channels,start_time"
    result = run(["ffprobe", *source, "-count_frames", "-show_entries", "stream=" + fields, "-of", "json"])
    try:
        streams = json.loads(result)["streams"]
        videos = [s for s in streams if s["codec_type"] == "video"]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if len(videos) != 1 or len(audio) != int(info["generate_audio"]):
            raise BridgeError("stream_mismatch")
        video = videos[0]
        w, h = video["width"], video["height"]
        duration = info["frames"] / info["fps"]
        if (f"{w}x{h}" != info["actual_resolution"] or w * h > 921600 or min(w, h) < 32
                or int(video["nb_read_frames"]) != info["frames"]
                or Fraction(video["avg_frame_rate"]) != info["fps"]
                or not math.isclose(float(video["duration"]), duration, abs_tol=.001)):
            raise BridgeError("video_mismatch")
        if audio:
            track = audio[0]
            if (int(track["sample_rate"]) != 32000 or track["channels"] != 2
                    or int(track["nb_read_frames"]) < 1 or abs(float(track["start_time"])) > .032
                    or not math.isclose(float(track["duration"]), duration, abs_tol=.032)):
                raise BridgeError("audio_mismatch")
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        raise BridgeError("invalid_mp4") from None
    run(["ffmpeg", "-nostdin", "-xerror", *source, "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"])
    return dict(width=w, height=h, duration=duration, audio_channels=2 if audio else 0,
                audio_sample_rate=32000 if audio else None)


def _matches(fd, metadata):
    if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_size != metadata["bytes"]:
        return False
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while block := os.read(fd, 256 * 1024):
        digest.update(block)
    return digest.hexdigest() == metadata["sha256"]


def check_destination(root, output):
    with parent(root, output, create=True) as directory:
        try:
            os.stat(output.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise BridgeError("output_conflict")


def publish(root, output, job, client, deadline):
    meta = job["metadata"]
    with parent(root, output, create=True) as directory:
        try:
            fd = os.open(output.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            pass
        else:
            try:
                if not _matches(fd, meta):
                    raise BridgeError("output_conflict")
                return _inspect(fd, job["info"], deadline), True
            finally:
                os.close(fd)

        name = f".{uuid.uuid4()}.part"
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o640, dir_fd=directory)
        try:
            with os.fdopen(fd, "w+b") as stream:
                for block in client.download(job["task_id"], meta):
                    if stream.tell() + len(block) > meta["bytes"]:
                        raise BridgeError("download_mismatch")
                    stream.write(block)
                stream.flush()
                os.fsync(fd)
                if not _matches(fd, meta):
                    raise BridgeError("download_mismatch")
                measured = _inspect(fd, job["info"], deadline)
                try:
                    os.link(name, output.name, src_dir_fd=directory, dst_dir_fd=directory)
                except FileExistsError:
                    raise BridgeError("output_conflict") from None
                return measured, False
        finally:
            os.unlink(name, dir_fd=directory)
