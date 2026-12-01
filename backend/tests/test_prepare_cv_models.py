from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from scripts import prepare_cv_models as models


@pytest.fixture
def release(monkeypatch):
    payload = b"synthetic weight fixture"
    asset = models.Asset("nested/model.onnx", "https://example.org/model.onnx", len(payload), sha256(payload).hexdigest())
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


def test_renews_an_expired_github_release_redirect_once(tmp_path, monkeypatch, release):
    asset, payload = release
    expired = "https://release-assets.githubusercontent.com/asset?jwt=expired-fixture"
    error = HTTPError(expired, 618, "expired redirect", {}, None)
    network = Mock(side_effect=[error, error])
    monkeypatch.setattr(models, "urlopen", network)
    monkeypatch.setattr(models, "sleep", Mock())
    with pytest.raises(ValueError, match="HTTP 618") as failure:
        models.prepare(tmp_path, None, False)
    requests = [call.args[0] for call in network.call_args_list]
    assert len(requests) == 2
    assert requests[0].full_url == asset.url
    assert requests[1].full_url.startswith(asset.url + "?refresh=")
    assert all(request.get_header("Cache-control") == "no-cache" for request in requests)
    assert "expired-fixture" not in str(failure.value)
    assert not (tmp_path / asset.relative).exists()

    network.reset_mock(side_effect=True)
    network.side_effect = [error, BytesIO(payload)]
    models.prepare(tmp_path, None, False)
    assert (tmp_path / asset.relative).read_bytes() == payload


@pytest.mark.parametrize(("status", "headers"), [(403, {}), (429, {}), (503, {"Retry-After": "60"}), (618, {})])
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
