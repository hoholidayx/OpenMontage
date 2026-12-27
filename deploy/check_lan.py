"""Read-only LAN smoke checks for a fresh backlot_simulate_run project."""

import argparse
import json
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import build_opener, ProxyHandler, Request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("--watch", action="store_true", help="wait for a live project change")
    args = parser.parse_args()
    pid = quote(args.project, safe="")
    opener = build_opener(ProxyHandler({}))

    def get(path, expected=200, **headers):
        req = Request("http://192.168.31.250:4750" + path, headers=headers)
        try:
            result = opener.open(req, timeout=20)
        except HTTPError as error:
            result = error
        if result.status != expected:
            raise RuntimeError(f"{path}: expected {expected}, got {result.status}")
        return result

    if args.watch:
        with get("/api/library/events") as stream:
            assert stream.headers.get_content_type() == "text/event-stream"
            assert json.loads(stream.readline()[6:])["type"] == "hello"
            print("SSE connected", flush=True)
            start = time.monotonic()
            for line in stream:
                if time.monotonic() - start > 60:
                    break
                if line.startswith(b"data: "):
                    event = json.loads(line[6:])
                    if event == {"type": "change", "project_id": args.project}:
                        print("SSE", event)
                        return
            raise TimeoutError("No matching project update")

    assert json.load(get("/api/health"))["app"] == "backlot"
    for path in ("/", "/p/" + pid):
        assert b"<html" in get(path).read().lower()
    assert any(p["project_id"] == args.project for p in json.load(get("/api/projects")))
    assert json.load(get(f"/api/project/{pid}/state"))["title"] == "The Last Lighthouse"
    assert get(f"/media/{pid}/assets/images/sc1.png").read().startswith(b"\x89PNG")
    assert get(f"/thumb/{pid}/assets/images/sc1.png").read().startswith(b"\xff\xd8")
    video = f"/media/{pid}/renders/test.mp4"
    with get(video, 206, Range="bytes=4-7") as chunk:
        assert chunk.headers["Content-Range"].startswith("bytes 4-7/")
        assert chunk.read() == b"ftyp"
    assert get(f"/thumb/{pid}/renders/test.mp4").read().startswith(b"\xff\xd8")
    get("/api/health", 400, Host="unlisted.invalid").close()
    for route in ("thumb", "media"):
        get(f"/{route}/{pid}/%2e%2e/project.json", 403).close()
    print("OK: HTML, library, state, PNG, posters, MP4 Range, Host and traversal")


if __name__ == "__main__":
    main()
