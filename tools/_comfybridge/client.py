"""Stateless Streamable HTTP (JSON responses) for the LAN ComfyBridge server."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
import uuid

import requests

VERSION = "2025-11-25"
IMAGE_TOOLS = {"image_submit", "image_status", "image_result"}
MODELS = ("chatr-omni", "qwen-image-2.1")
PRESETS = ("fast", "quality")
LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))


class BridgeError(Exception):
    """Only expose controlled codes. Never forward MCP error bodies or request data."""


class Rejected(BridgeError):
    """A structured MCP business error, distinct from a lost HTTP receipt."""


def code(value, default="protocol_error"):
    return value if isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", value) else default


@dataclass(frozen=True)
class Settings:
    url: str
    state: Path
    model: str
    preset: str
    enabled: bool


def settings(projects):
    try:
        url = os.environ["COMFYBRIDGE_MCP_URL"]
        parsed = urlsplit(url)
        host = ipaddress.IPv4Address(parsed.hostname)
        root = Path(os.environ["COMFYBRIDGE_STATE_DIR"]).resolve(strict=True)
        model = os.getenv("COMFYBRIDGE_IMAGE_MODEL", MODELS[0])
        preset = os.getenv("COMFYBRIDGE_IMAGE_PRESET", PRESETS[0])
        if (not parsed.port or url != f"http://{host}:{parsed.port}/mcp"
                or not any(host in network for network in LAN)
                or not root.is_dir() or not os.access(root, os.W_OK | os.X_OK)
                or root.is_relative_to(projects.resolve()) or os.name != "posix"
                or model not in MODELS or preset not in PRESETS
                or os.getenv("COMFYBRIDGE_IMAGE_CONCURRENCY", "1") != "1"):
            return None
        return Settings(url, root, model, preset, os.getenv("COMFYBRIDGE_IMAGE_ENABLED") == "1")
    except (KeyError, ValueError, OSError, RuntimeError, TypeError):
        return None


class Client:
    def __init__(self, config, deadline, *, discovery_only=True):
        self.url = config.url
        self.enabled = config.enabled and not discovery_only
        self.deadline = deadline
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Accept": "application/json, text/event-stream",
                                     "Content-Type": "application/json", "MCP-Protocol-Version": VERSION})
        self.connected = False

    def close(self):
        self.session.close()

    def _rpc(self, method, params):
        if method == "tools/call" and not self.enabled:
            raise BridgeError("generation_disabled")
        message = dict(jsonrpc="2.0", method=method, params=params)
        if method != "notifications/initialized":
            message["id"] = str(uuid.uuid4())
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
        if len(body) > 48 * 1024**2:
            raise BridgeError("request_too_large")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BridgeError("timeout")
        fetch = params.get("name") == "image_result"
        limit = (64 if fetch else 2) * 1024**2
        try:
            with self.session.post(self.url, data=body, stream=True, allow_redirects=False,
                                   timeout=(min(5, remaining), min(300 if fetch else 60, remaining))) as res:
                if res.status_code in (408, 429) or res.status_code >= 500:
                    raise BridgeError("transport_error")
                if not 200 <= res.status_code < 300:
                    raise BridgeError("http_rejected")
                if "id" not in message:
                    return
                raw = bytearray()
                for chunk in res.iter_content(65536):
                    if time.monotonic() >= self.deadline:
                        raise BridgeError("timeout")
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise BridgeError("response_too_large")
                reply = json.loads(raw)
        except requests.RequestException:
            raise BridgeError("transport_error") from None
        except (ValueError, RecursionError):
            raise BridgeError("protocol_error") from None
        if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0"
                or reply.get("id") != message["id"] or "error" in reply
                or not isinstance(reply.get("result"), dict)):
            raise BridgeError("protocol_error")
        return reply["result"]

    def connect(self):
        if self.connected:
            return
        hello = self._rpc("initialize", dict(protocolVersion=VERSION, capabilities={},
                                             clientInfo=dict(name="openmontage", version="1")))
        if hello.get("protocolVersion") != VERSION:
            raise BridgeError("protocol_version")
        self._rpc("notifications/initialized", {})
        self.connected = True

    def catalog(self):
        self.connect()
        tools = {}
        params = {}
        for _ in range(16):
            page = self._rpc("tools/list", params)
            for item in page.get("tools", []):
                tools[item["name"]] = item["inputSchema"].get("properties", {})
            if not page.get("nextCursor"):
                break
            params = {"cursor": page["nextCursor"]}
        if not IMAGE_TOOLS.issubset(tools) or any(
            "task_id" not in tools[name] for name in ("image_status", "image_result")
        ):
            raise BridgeError("missing_image_tools")
        return tools["image_submit"]

    def call(self, name, task_id, args=None):
        if not self.enabled or name not in IMAGE_TOOLS:
            raise BridgeError("generation_disabled")
        self.connect()
        arguments = dict(args, request_id=task_id) if name == "image_submit" else {"task_id": task_id}
        reply = self._rpc("tools/call", dict(name=name, arguments=arguments))
        data = reply.get("structuredContent")
        if not isinstance(data, dict) or data.get("task_id", task_id) != task_id:
            raise BridgeError("invalid_receipt")
        if reply.get("isError"):
            raise Rejected(code(data.get("error_code")))
        if data.get("task_id") != task_id:
            raise BridgeError("invalid_receipt")
        return data, reply.get("content", [])
