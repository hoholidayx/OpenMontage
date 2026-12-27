"""Project-scoped file access. Private snapshots never reside in a Backlot project."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import stat
import uuid

from PIL import Image, ImageOps

from .client import BridgeError

MIB = 1024**2


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def paths(root, inputs, *, video=False):
    root = root.resolve()

    def path(value, base):
        p = Path(value)
        if ".." in p.parts or "://" in str(value):
            raise BridgeError("invalid_path")
        if p.parts[:1] == ("projects",):
            return root.joinpath(*p.parts[1:])
        return p if p.is_absolute() else base / p

    explicit = inputs.get("project_dir")
    base = path(explicit, root) if explicit else root
    output = path(inputs["output_path"], base)
    relative = output.relative_to(root)
    folder, ext = ("video", ".mp4") if video else ("images", ".png")
    if (len(relative.parts) < 4 or relative.parts[1:3] != ("assets", folder)
            or output.suffix.lower() != ext):
        raise BridgeError(f"require_project_{ext[1:]}_output")
    project = root / relative.parts[0]
    if (explicit and project != base) or not project.is_dir() or project.is_symlink():
        raise BridgeError("invalid_project")
    refs = [path(item, project) for item in inputs.get("image_paths", [])]
    if "image_path" in inputs:
        if refs:
            raise BridgeError("ambiguous_references")
        refs.append(path(inputs["image_path"], project))
    for ref in refs:
        if not ref.is_relative_to(project) or ref == output:
            raise BridgeError("invalid_reference_path")
    return output, refs


@contextmanager
def parent(root, path, *, create=False):
    # Walk from a trusted directory descriptor; reject symlinks even during a rename.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for i, part in enumerate(path.relative_to(root).parts[:-1]):
            if create and i > 0:
                try:
                    os.mkdir(part, mode=0o750, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(fd, name, limit):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise BridgeError("invalid_media_file")
        raw = stream.read(limit + 1)
        if len(raw) != info.st_size:
            raise BridgeError("media_file_changed")
        return raw


def existing(root, output):
    with parent(root, output, create=True) as fd:
        try:
            return sha(_read(fd, output.name, 48 * MIB))
        except FileNotFoundError:
            return None


def publish(root, output, raw):
    with parent(root, output, create=True) as fd:
        name = f".{uuid.uuid4()}.part"
        handle = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if _read(fd, name, len(raw)) != raw:
                raise BridgeError("write_verification_failed")
            try:
                os.link(name, output.name, src_dir_fd=fd, dst_dir_fd=fd)
            except FileExistsError:
                if _read(fd, output.name, 48 * MIB) != raw:
                    raise BridgeError("output_conflict")
        finally:
            os.unlink(name, dir_fd=fd)


def png(raw, *, expected=None, orient=False):
    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as img:
            if (img.width > 8192 or img.height > 8192 or img.width * img.height > 32_000_000
                    or getattr(img, "is_animated", False)):
                raise BridgeError("invalid_image")
            if expected and (img.format != "PNG" or img.size != expected):
                raise BridgeError("output_invalid")
            if img.format == "PNG":
                if not raw.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
                    raise BridgeError("invalid_png")
                img.verify()
                with Image.open(io.BytesIO(raw), formats=("PNG",)) as check:
                    check.load()
                    if orient and check.getexif().get(274, 1) != 1:
                        out = io.BytesIO()
                        ImageOps.exif_transpose(check).save(out, "PNG")
                        return out.getvalue()
                return raw
            stream = io.BytesIO()
            ImageOps.exif_transpose(img).convert("RGBA" if "A" in img.getbands() else "RGB").save(stream, "PNG")
            return stream.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise BridgeError("invalid_image") from None


def references(root, refs, *, video=False):
    per_image, combined = (36, 36) if video else (20, 32)
    result = []
    total = 0
    for ref in refs:
        with parent(root, ref) as fd:
            data = png(_read(fd, ref.name, per_image * MIB), orient=video)
        total += len(data)
        if len(data) > per_image * MIB or total > combined * MIB:
            raise BridgeError("references_too_large")
        result.append(data)
    return result
