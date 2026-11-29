"""Decode evidence rather than trusting a JPEG prefix or file extension."""
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image
import numpy as np
import pytest

from backend.app.main import app
from backend.tests.test_api import login, violation_row, parking_row


def jpeg_bytes(progressive=False):
    out = BytesIO()
    Image.new("RGB", (48, 32), (48, 90, 150)).save(out, format="JPEG", progressive=progressive)
    return out.getvalue()


@pytest.mark.parametrize("data", [
    b"\xff\xd8\xff",
    b"\xff\xd8\xff\xd9",
    b"\xff\xd8\xffgarbage\xff\xd9",
    jpeg_bytes()[:-2],
    jpeg_bytes()[:300],
    jpeg_bytes()[:300] + b"\xff\xd9",
])
def test_corrupt_or_truncated_evidence_is_404(app_state, data):
    path = app_state.frames / "corrupt.jpg"
    path.write_bytes(data)
    with TestClient(app) as client:
        headers = login(client)
        vid = violation_row(shot_detect=str(path))
        pid = parking_row(shot_in=str(path))
        for url in [f"/api/violations/{vid}/evidence/detected", f"/api/parkings/{pid}/evidence/enter"]:
            assert client.get(url).status_code == 401
            assert client.get(url, headers=headers).status_code == 404


@pytest.mark.parametrize("progressive", [False, True])
def test_complete_jpegs_are_returned_unchanged(app_state, progressive):
    data = jpeg_bytes(progressive)
    path = app_state.frames / "valid.jpg"
    path.write_bytes(data)
    vid = violation_row(shot_detect=str(path))
    with TestClient(app) as client:
        response = client.get(f"/api/violations/{vid}/evidence/detected", headers=login(client))
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("progressive", [False, True])
def test_truncated_entropy_with_forged_end_marker_is_404(app_state, progressive):
    # The full header survives. Pillow's load/verify can recover this incomplete
    # entropy stream by filling missing pixels, despite a syntactically valid EOI.
    pixels = np.random.default_rng(17).integers(0, 256, (96, 128, 3), dtype=np.uint8)
    encoded = BytesIO()
    Image.fromarray(pixels).save(encoded, "JPEG", quality=90, progressive=progressive)
    complete = encoded.getvalue()
    cutoff = int(len(complete) * .8)
    assert cutoff > complete.index(b"\xff\xda") + 100
    path = app_state.frames / "truncated-entropy.jpg"
    path.write_bytes(complete[:cutoff] + b"\xff\xd9")
    vid = violation_row(shot_detect=str(path))
    with TestClient(app) as client:
        response = client.get(f"/api/violations/{vid}/evidence/detected", headers=login(client))
    assert response.status_code == 404


@pytest.mark.parametrize("mode", ["L", "CMYK"])
def test_valid_grayscale_and_cmyk_evidence_remains_supported(app_state, mode):
    buffer = BytesIO()
    Image.new(mode, (48, 32)).save(buffer, "JPEG")
    data = buffer.getvalue()
    path = app_state.frames / (mode + ".jpg")
    path.write_bytes(data)
    vid = violation_row(shot_detect=str(path))
    with TestClient(app) as client:
        response = client.get(f"/api/violations/{vid}/evidence/detected", headers=login(client))
    assert response.status_code == 200
    assert response.content == data


def test_pixel_limit_rejects_before_native_pixel_allocation(app_state, monkeypatch):
    from backend.app import evidence
    encoded = BytesIO()
    Image.new("L", (6000, 4001)).save(encoded, "JPEG")  # 24,006,000 pixels.
    path = app_state.frames / "too-many-pixels.jpg"
    path.write_bytes(encoded.getvalue())

    def no_full_decode(*args, **kwargs):
        raise AssertionError("Oversized dimensions must fail before decoding pixels")

    monkeypatch.setattr(evidence.simplejpeg, "decode_jpeg", no_full_decode)
    with pytest.raises(ValueError, match="oversized"):
        evidence.read_jpeg(str(path))
