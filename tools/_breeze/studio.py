"""Studio-only HTTP requests. Never retry a synthesis POST."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import subprocess
from urllib.parse import urlsplit


class SpeechError(Exception):
    def __init__(self, reason, state="failed"):
        super().__init__(reason)
        self.state = state


def _ready(host, port):
    with closing(HTTPConnection(host, port, timeout=5)) as conn:
        try:
            conn.connect()
        except ConnectionRefusedError:
            return False
        conn.request("GET", "/openapi.json", headers={"X-Pi-Speech-Submit": "1"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError
            spec = json.loads(response.read(2**20))
            if not isinstance(spec["paths"]["/v1/audio/speech"]["post"], dict):
                raise ValueError
    return True


def ensure_ready(base_url):
    # Only a refused TCP connection to the validated, configured IPv4 may start Studio.
    endpoint = urlsplit(base_url)
    host, port = endpoint.hostname, endpoint.port
    try:
        if _ready(host, port):
            return
        command = ("cd ~/workspace/tts-runtime && "
                   f"TTS_HOST={host} TTS_PORT={port} .venv/bin/python studio/service.py start")
        subprocess.run(
            ["/usr/bin/ssh", "-nT", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=5", "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
             host, command],
            check=True, timeout=60, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if not _ready(host, port):
            raise SpeechError("Studio still refused the connection after startup.")
    except subprocess.SubprocessError:
        raise SpeechError("Studio SSH startup failed. No speech submitted.") from None
    except (OSError, HTTPException, ValueError, TypeError, KeyError):
        raise SpeechError("Studio Speech preflight failed. No speech submitted.") from None


def synthesize(base_url, body):
    endpoint = urlsplit(base_url)
    payload = json.dumps(body, ensure_ascii=False).encode()
    with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=300)) as conn:
        try:
            conn.request("POST", "/v1/audio/speech", payload, {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                status = response.status
                if status != 200:
                    state = "failed" if 400 <= status < 500 and status != 408 else "uncertain"
                    raise SpeechError(f"Studio Speech HTTP {status}", state)
                if response.getheader("X-Finish-Reason") == "length":
                    raise SpeechError("Studio reached the speech length limit.", "uncertain")
                limit = 32 * 1024 * 1024
                wav = response.read(limit + 1)
                if len(wav) > limit or response.length:
                    raise SpeechError("Invalid Studio response length.", "uncertain")
                return wav
        except (OSError, HTTPException):
            raise SpeechError("Incomplete Studio response. Check the job before retrying.", "uncertain") from None
