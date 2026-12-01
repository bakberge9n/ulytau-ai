from hashlib import sha256
from io import BytesIO
import subprocess
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from scripts import prepare_cv_models as models


@pytest.fixture
def release(monkeypatch):
    payload = b"synthetic weight fixture"
    asset = models.Asset("nested/model.onnx", "https://example.org/model.onnx",
                         "https://api.github.com/repos/example/repo/releases/assets/1",
                         len(payload), sha256(payload).hexdigest())
    monkeypatch.setattr(models, "ASSETS", (asset,))
    return asset, payload


def test_copy_from_local_and_recheck_without_network(tmp_path, monkeypatch, release):
    asset, payload = release
    source, target = tmp_path / "source", tmp_path / "models"
    file = source / asset.relative
    file.parent.mkdir(parents=True)
    file.write_bytes(payload)
    network = Mock(side_effect=AssertionError("local provisioning must not use the network"))
    monkeypatch.setattr(models, "urlopen", network)

    models.prepare(target, source, False)
    models.prepare(target, None, True)
    assert (target / asset.relative).read_bytes() == payload
    assert list((target / asset.relative).parent.iterdir()) == [target / asset.relative]
    network.assert_not_called()


def test_missing_and_corrupt_assets_fail_without_replacing_them(tmp_path, monkeypatch, release):
    asset, payload = release
    file = tmp_path / asset.relative
    network = Mock(side_effect=AssertionError("an existing model must be checked before downloading"))
    monkeypatch.setattr(models, "urlopen", network)

    with pytest.raises(ValueError, match="expected SHA-256"):
        models.prepare(tmp_path, None, True)
    assert not file.exists()
    file.parent.mkdir()
    original = b"!" + payload[1:]
    file.write_bytes(original)
    with pytest.raises(ValueError, match="expected SHA-256"):
        models.prepare(tmp_path, None, False)
    assert file.read_bytes() == original
    network.assert_not_called()


def test_retries_transient_http_error_and_verifies_download(tmp_path, monkeypatch, release):
    asset, payload = release
    network = Mock(side_effect=[HTTPError(asset.url, 502, "upstream", {}, None), BytesIO(payload)])
    pause = Mock()
    monkeypatch.setattr(models, "urlopen", network)
    monkeypatch.setattr(models, "sleep", pause)
    models.prepare(tmp_path, None, False)
    assert (tmp_path / asset.relative).read_bytes() == payload
    assert network.call_count == 2
    pause.assert_called_once_with(1)


def test_uses_public_release_api_once_to_recover_from_http_618(tmp_path, monkeypatch, release):
    asset, payload = release
    expired = "https://release-assets.githubusercontent.com/asset?jwt=expired-fixture"
    error = HTTPError(expired, 618, "expired redirect", {}, None)
    network = Mock(side_effect=error)
    monkeypatch.setattr(models, "urlopen", network)
    alternative = Mock(side_effect=ValueError("release unavailable"))
    monkeypatch.setattr(models, "download_from_api", alternative)
    with pytest.raises(ValueError, match="release unavailable") as failure:
        models.prepare(tmp_path, None, False)
    network.assert_called_once()
    alternative.assert_called_once_with(asset)
    request = network.call_args.args[0]
    assert request.full_url == asset.url and request.get_header("Cache-control") == "no-cache"
    assert "expired-fixture" not in str(failure.value)
    assert not (tmp_path / asset.relative).exists()

    alternative.side_effect = None
    alternative.return_value = payload
    models.prepare(tmp_path, None, False)
    assert (tmp_path / asset.relative).read_bytes() == payload


def test_public_api_failure_does_not_publish_a_file_or_retry_the_api(tmp_path, monkeypatch, release):
    asset, _ = release
    monkeypatch.setattr(models, "urlopen", Mock(side_effect=HTTPError(asset.url, 618, "expired", {}, None)))
    curl = Mock(side_effect=subprocess.CalledProcessError(22, ["curl"], stderr=b"private redirect"))
    monkeypatch.setattr(models.subprocess, "run", curl)
    with pytest.raises(ValueError, match="public API could not serve the file") as failure:
        models.prepare(tmp_path, None, False)
    curl.assert_called_once()
    args = curl.call_args.args[0]
    assert args[-1] == asset.api_url and "Accept: application/octet-stream" in args
    assert "private redirect" not in str(failure.value)
    assert not (tmp_path / asset.relative).exists()


@pytest.mark.parametrize(("status", "headers"), [(403, {}), (429, {}), (503, {"Retry-After": "60"}),
                                                    (618, {"Retry-After": "60"})])
def test_does_not_repeatedly_request_denied_or_rate_limited_assets(tmp_path, monkeypatch, release, status, headers):
    asset, _ = release
    network = Mock(side_effect=HTTPError(asset.url, status, "upstream", headers, None))
    monkeypatch.setattr(models, "urlopen", network)
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        models.prepare(tmp_path, None, False)
    assert not (tmp_path / asset.relative).exists()
    network.assert_called_once()


def test_mismatched_download_is_never_published(tmp_path, monkeypatch, release):
    asset, payload = release
    monkeypatch.setattr(models, "urlopen", Mock(return_value=BytesIO(b"!" + payload[1:])))
    with pytest.raises(ValueError, match="differs from the pinned release"):
        models.prepare(tmp_path, None, False)
    assert not (tmp_path / asset.relative).exists()


def test_gpu_cache_uses_pinned_rtdetr_and_omits_stock_plate_detector(tmp_path, monkeypatch):
    payload = b"gpu detection weights"
    gpu_asset = models.Asset(models.RTDETR.relative, "https://example.org/model", None,
                             len(payload), sha256(payload).hexdigest())
    stock = models.assets_for(models.STOCK_PLATE_BACKEND)
    assert models.RTDETR in models.assets_for(models.OPENVINO_PLATE_BACKEND)
    assert models.RTDETR not in stock
    stock_plate, = [asset for asset in stock if asset.relative == models.YOLOV9_FILE]
    monkeypatch.setattr(models, "ASSETS", (stock_plate,))
    monkeypatch.setattr(models, "RTDETR", gpu_asset)
    source, target = tmp_path / "source", tmp_path / "target"
    file = source / gpu_asset.relative
    file.parent.mkdir(parents=True)
    file.write_bytes(payload)
    network = Mock(side_effect=AssertionError("offline provisioning must not use the network"))
    monkeypatch.setattr(models, "urlopen", network)

    models.prepare(target, source, False, plate_detector=models.OPENVINO_PLATE_BACKEND)
    models.prepare(target, None, True, plate_detector=models.OPENVINO_PLATE_BACKEND)
    assert (target / gpu_asset.relative).read_bytes() == payload
    assert not (target / models.YOLOV9_FILE).exists()
    network.assert_not_called()
