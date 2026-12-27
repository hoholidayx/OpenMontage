"""Breeze request planning with the existing NAS job and segment identities."""
from __future__ import annotations

import hashlib
import json
import re
import secrets


def digest(value):
    # Preserve the previous client's JSON.stringify field order and UTF-8 encoding.
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def call_key(backend, args, request_id):
    return digest([args, backend["baseURL"], backend["model"], backend["voices"][args["voice"]],
                   backend.get("cfg4"), backend.get("cfg4Verified"), request_id])


def units(text):
    return len(text.encode("utf-16-le")) // 2


def split(text):
    """Prefer paragraphs, complete sentences, then clauses. Keep cues intact."""
    start = 0
    last = len(text.rstrip())
    for paragraph in re.finditer(r"[^\r\n]+(?:[\r\n]+|$)", text):
        for sentence in re.finditer(
            r""".+?(?:[。！？!?]+[”’」』"']*\s*|\.(?=\s)\s*|\Z)""", paragraph[0], re.S
        ):
            offset = paragraph.start() + sentence.start()
            if units(text[start:offset] + sentence[0]) > 100 and text[start:offset].strip():
                yield text[start:offset]
                start = offset
            if units(sentence[0]) <= 100:
                continue
            boundary = start
            for token in re.finditer(r"\[[^\]\r\n]*\]|<[^>\r\n]*>|.", sentence[0], re.S):
                pos = offset + token.start()
                if units(text[start:pos]) >= 100:
                    end = boundary if units(text[start:boundary]) > 50 else pos
                    if text[start:end].strip():
                        yield text[start:end]
                        start = end
                if token[0] in "，,、；;：:" or token[0].isspace():
                    boundary = offset + token.end()
        end = paragraph.end()
        if text[start:end].strip():
            if end >= last:
                end = len(text)
            yield text[start:end]
            start = end
            if end == len(text):
                break


def make_plan(backend, args, seed=None):
    voice = args["voice"]
    ref = backend["voices"][voice]
    body = dict(model=backend["model"], response_format="wav", ref_audio=ref["ref_audio"],
                ref_text=ref["ref_text"], stream=False, temperature=0.85, top_p=1, top_k=50)
    if instruct := args.get("instruct", "").strip():
        body["instruct"] = instruct
        if backend.get("cfg4"):
            if backend.get("cfg4Verified") is not True:
                raise ValueError("Unverified CFG4")
            body["cfg_scale"] = 4
    if seed is None:
        seed = args.get("seed")
    if seed is None:
        seed = secrets.randbits(32)
    url = backend["baseURL"] + "/audio/speech"
    identity = digest(["openmontage", "studio", url, "breeze-mlx", voice, ref["revision"], body])
    segments = []
    start = 0
    for index, text in enumerate(split(args["text"])):
        end = start + units(text)
        params = dict(seed=(seed + index) % 2**32, max_tokens=max(375, 80 + len(text.strip()) * 6))
        segments.append(dict(start=start, end=end, params=params, key=digest([identity, text, params])))
        start = end
    if not segments or start != units(args["text"]):
        raise ValueError("Invalid speech text")
    return dict(url=url, body=body, text=args["text"], segments=segments, ensureStarted=True)


def segment_text(plan):
    # Persisted offsets are UTF-16 code units, including in pre-migration tasks.
    raw = plan["text"].encode("utf-16-le")
    for part in plan["segments"]:
        yield raw[part["start"] * 2:part["end"] * 2].decode("utf-16-le")
