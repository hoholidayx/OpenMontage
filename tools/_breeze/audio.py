"""Strict PCM16 validation, assembly and atomic publication."""
from __future__ import annotations

import io
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import wave
from typing import NamedTuple


class Audio(NamedTuple):
    rate: int
    channels: int
    pcm: bytes

    @property
    def metadata(self):
        return dict(sample_rate=self.rate, channels=self.channels,
                    duration_seconds=len(self.pcm) / (self.rate * self.channels * 2))

    def encode(self):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            out.setparams((self.channels, 2, self.rate, 0, "NONE", ""))
            out.writeframes(self.pcm)
        return buf.getvalue()


def decode(wav: bytes, max_tokens=None) -> Audio:
    # wave.open alone accepts concatenated RIFF files and short data chunks.
    if (len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE"
            or int.from_bytes(wav[4:8], "little") + 8 != len(wav)):
        raise ValueError
    pos = 12
    rate = channels = 0
    pcm = None
    while pos < len(wav):
        if pos + 8 > len(wav):
            raise ValueError
        tag, size = struct.unpack_from("<4sI", wav, pos)
        start = pos + 8
        pos = start + size + size % 2
        if pos > len(wav):
            raise ValueError
        if tag == b"fmt ":
            if rate or size < 16:
                raise ValueError
            fmt, channels, rate, bps, align, bits = struct.unpack_from("<HHIIHH", wav, start)
            if (fmt != 1 or bits != 16 or not 0 < channels <= 2 or not 0 < rate <= 192000
                    or align != channels * 2 or bps != align * rate):
                raise ValueError
        elif tag == b"data":
            if pcm is not None or not rate or size % (2 * channels):
                raise ValueError
            pcm = wav[start:start + size]
    if not pcm or not any(pcm):
        raise ValueError
    audio = Audio(rate, channels, pcm)
    if max_tokens and not 1 < audio.metadata["duration_seconds"] * 12.5 < max_tokens - 1:
        raise ValueError
    return audio


def assemble(parts, speed):
    chunks = []
    rate = channels = None
    for audio, pause in parts:
        if rate and (rate, channels) != (audio.rate, audio.channels):
            raise ValueError("Inconsistent speech format")
        rate, channels = audio.rate, audio.channels
        chunks.append(audio.pcm)
        if pause:
            chunks.append(bytes(int(rate * .35 + .5) * channels * 2))
    pcm = b"".join(chunks)
    if speed != 1:
        fmt = ["-f", "s16le", "-ar", str(rate), "-ac", str(channels)]
        pcm = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", *fmt, "-i", "pipe:0",
             "-af", f"atempo={speed}", *fmt, "pipe:1"],
            input=pcm, capture_output=True, check=True, timeout=120,
        ).stdout
    return Audio(rate, channels, pcm).encode()


def publish(path: Path, wav: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(wav)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if temp.read_bytes() != wav:
                raise OSError("WAV verification failed")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
