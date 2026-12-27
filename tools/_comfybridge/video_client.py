"""Video MCP plus the three same-origin HTTP reads exposed by ComfyBridge."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import time
import uuid

import requests

from .client import BridgeError, Rejected, Transport, VIDEO_TOOLS, code


def valid_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


class VideoClient(Transport):
    kind = "video"
    tools = VIDEO_TOOLS

    @contextmanager
    def _read(self, path, *, params=None):
        if path != "/api/v1/video/capabilities" and not self.enabled:
            raise BridgeError("generation_disabled")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BridgeError("timeout")
        try:
            with self.session.get(self.url.removesuffix("/mcp") + path, params=params,
                                  headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                                  timeout=(min(5, remaining), min(120, remaining)),
                                  stream=True, allow_redirects=False) as response:
                if response.status_code in (408, 429) or response.status_code >= 500:
                    raise BridgeError("transport_error")
                if response.status_code != 200:
                    raise BridgeError("http_rejected")
                yield response
        except requests.RequestException:
            raise BridgeError("transport_error") from None

    def _json(self, path, **kwargs):
        raw = bytearray()
        with self._read(path, **kwargs) as response:
            for block in response.iter_content(65536):
                raw.extend(block)
                if len(raw) > 2 * 1024**2:
                    raise BridgeError("response_too_large")
                if time.monotonic() >= self.deadline:
                    raise BridgeError("timeout")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise BridgeError("protocol_error") from None
        if not isinstance(data, dict):
            raise BridgeError("protocol_error")
        return data

    def _call(self, name, **args):
        if not self.enabled or name not in self.tools:
            raise BridgeError("generation_disabled")
        self.connect()
        reply = self._rpc("tools/call", dict(name=name, arguments=args))
        data = reply.get("structuredContent")
        if not isinstance(data, dict):
            raise BridgeError("invalid_receipt")
        if reply.get("isError"):
            error = Rejected(code(data.get("error_code")))
            details = data.get("details")
            suggestion = details.get("suggested_resolution") if isinstance(details, dict) else None
            if isinstance(suggestion, str) and re.fullmatch(r"[0-9]{1,5}x[0-9]{1,5}", suggestion):
                error.suggestion = suggestion
            raise error
        return data

    def capabilities(self):
        tools = self.list_tools()
        if not (self.tools - {"video_capabilities"}).issubset(tools):
            raise BridgeError("missing_video_tools")
        if self.enabled and "video_capabilities" in tools:
            return self._call("video_capabilities")
        return self._json("/api/v1/video/capabilities")

    def submit(self, key, payload):
        return self._call("video_submit", request_id=key, **payload)

    def lookup(self, key):
        page = self._json("/api/v1/jobs", params={"request_key": key})
        items = page.get("items")
        if not isinstance(items, list) or page.get("next_cursor") is not None or len(items) > 1:
            raise BridgeError("ambiguous_lookup")
        if not items:
            return None
        if not isinstance(items[0], dict) or items[0].get("request_key", key) != key:
            raise BridgeError("lookup_mismatch")
        return items[0]

    def status(self, task_id):
        return self._call("video_status", task_id=task_id)

    def result(self, task_id):
        data = self._call("video_result", task_id=task_id)
        if (not valid_id(task_id) or data.get("task_id") != task_id
                or data.get("download_path") != f"/api/v1/jobs/{task_id}/result"
                or data.get("mime_type") != "video/mp4" or type(data.get("bytes")) is not int
                or not 0 < data["bytes"] <= 1024**3 or not isinstance(data.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", data["sha256"])):
            raise BridgeError("result_mismatch")
        return {k: data[k] for k in ("bytes", "sha256")}

    def download(self, task_id, metadata):
        if not valid_id(task_id):
            raise BridgeError("invalid_receipt")
        with self._read(f"/api/v1/jobs/{task_id}/result") as response:
            headers = response.headers
            if (headers.get("Content-Type", "").split(";")[0] != "video/mp4"
                    or headers.get("Content-Length", str(metadata["bytes"])) != str(metadata["bytes"])
                    or headers.get("X-Content-SHA256", metadata["sha256"]) != metadata["sha256"]):
                raise BridgeError("download_mismatch")
            for block in response.iter_content(256 * 1024):
                if time.monotonic() >= self.deadline:
                    raise BridgeError("timeout")
                yield block
