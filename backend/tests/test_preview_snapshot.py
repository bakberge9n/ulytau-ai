from io import BytesIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
import pytest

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


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows open files deny atomic replacement')
@pytest.mark.parametrize('artifact', ['snapshot', 'heartbeat'])
def test_windows_runtime_publication_recovers_when_a_reader_finishes(monkeypatch, tmp_path, artifact):
    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    camera = 'CAM-01'
    if artifact == 'snapshot':
        path = runtime.snapshot_path(camera)
        path.parent.mkdir(parents=True)
        colors = ('red', 'green')
        images = []
        for color in colors:
            image = BytesIO()
            Image.new('RGB', (16, 16), color).save(image, format='JPEG')
            images.append(image.getvalue())
        path.write_bytes(images[0])
        encoder = SimpleNamespace(tobytes=lambda: images[1])
        monkeypatch.setitem(sys.modules, 'cv2', SimpleNamespace(imencode=lambda *_: (True, encoder)))
    else:
        runtime.write_status(camera, 'preview', frames=1, now=100)
        path = next(runtime.runtime_path().glob('*.json'))

    original = path.read_bytes()
    real_replace = os.replace
    blocked = []
    with path.open('rb') as reader:
        def replace_after_reader_closes(source, destination):
            if Path(destination) != path:
                return real_replace(source, destination)
            try:
                return real_replace(source, destination)
            except PermissionError as error:
                blocked.append(error.winerror)
                assert reader.read() == original
                reader.close()
                raise

        monkeypatch.setattr(runtime.os, 'replace', replace_after_reader_closes)
        if artifact == 'snapshot':
            assert runtime.write_preview(camera, object())
        else:
            runtime.write_status(camera, 'preview', frames=2, now=102)

    assert blocked in ([5], [32])
    assert list(path.parent.iterdir()) == [path]
    if artifact == 'snapshot':
        assert evidence.read_jpeg(str(path)) == images[1]
    else:
        assert json.loads(path.read_bytes())['frames'] == 2
