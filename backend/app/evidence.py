"""Bounded evidence reads: native strict JPEG decode, unchanged validated bytes.

Decoder validity is not authenticity: validly re-encoded or edited images cannot
be detected without a separate capture signature/integrity record.
"""
from pathlib import Path
import os

import simplejpeg

from . import config

MAX_JPEG_BYTES = 20 * 1024 * 1024
MAX_JPEG_PIXELS = 24_000_000


def read_jpeg(stored_path: str, *, allowed_root: Path | None = None) -> bytes:
    return read_jpeg_snapshot(stored_path, allowed_root=allowed_root)[0]


def read_jpeg_snapshot(stored_path: str, *, allowed_root: Path | None = None) -> tuple[bytes, float]:
    """Return validated bytes and mtime from the same opened file descriptor.

    ``allowed_root`` is for the trusted offline restore tool, never an HTTP
    parameter. Ordinary reads always use this instance's evidence directory.
    """
    candidate = Path(stored_path)
    if not candidate.is_absolute():
        candidate = config.PROJECT_ROOT / candidate
    candidate = candidate.resolve(strict=True)
    root = config.frames_path() if allowed_root is None else Path(allowed_root).resolve(strict=True)
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise ValueError("Outside evidence directory")
    with candidate.open("rb") as source:
        content = source.read(MAX_JPEG_BYTES + 1)
        captured_mtime = os.fstat(source.fileno()).st_mtime
    if len(content) > MAX_JPEG_BYTES or not content.startswith(b"\xff\xd8\xff") or not content.endswith(b"\xff\xd9"):
        raise ValueError("Incomplete or oversized JPEG")
    height, width, colorspace, _ = simplejpeg.decode_jpeg_header(content, strict=True)
    if height <= 0 or width <= 0 or height * width > MAX_JPEG_PIXELS:
        raise ValueError("Invalid or oversized evidence image")
    # Pillow load/verify may recover an incomplete entropy stream when a forged
    # EOI marker is appended. libturbojpeg strict=True rejects native warnings,
    # including premature end-of-data, rather than accepting repaired pixels.
    # Decode every component; do not downscale or skip chroma for validation.
    output_colorspace = "CMYK" if colorspace in {"CMYK", "YCCK"} else "RGB"
    pixels = simplejpeg.decode_jpeg(content, colorspace=output_colorspace, strict=True)
    if pixels.shape[:2] != (height, width):
        raise ValueError("Decoded image dimensions differ from its header")
    return content, captured_mtime
