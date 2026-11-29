from io import BytesIO
import os

from fastapi.testclient import TestClient
from PIL import Image

from backend.app import evidence, runtime
from backend.app.main import app
from backend.tests.test_api import login


def test_preview_bytes_and_timestamp_survive_atomic_replacement(monkeypatch):
    path = runtime.snapshot_path('CAM-01')
    path.parent.mkdir(parents=True, exist_ok=True)
    image = BytesIO()
    Image.new('RGB', (16, 16), 'yellow').save(image, format='JPEG')
    payload = image.getvalue()
    path.write_bytes(payload)
    os.utime(path, (100, 100))
    real_decode = evidence.simplejpeg.decode_jpeg
    def decode_then_replace(*args, **kwargs):
        pixels = real_decode(*args, **kwargs)
        # The preview can be rotated/removed once a request already owns its
        # bytes. Its timestamp must come from that same opened image.
        path.unlink()
        return pixels
    monkeypatch.setattr(evidence.simplejpeg, 'decode_jpeg', decode_then_replace)
    with TestClient(app, raise_server_exceptions=False) as client:
        result = client.get('/api/cameras/CAM-01/frame', headers=login(client))
    assert result.status_code == 200
    assert result.content == payload
    assert float(result.headers['x-frame-timestamp']) == 100
    assert result.headers['cache-control'] == 'private, no-store'
    assert result.headers['x-content-type-options'] == 'nosniff'
