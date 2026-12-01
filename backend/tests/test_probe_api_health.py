import json
import ssl
from unittest.mock import Mock

import pytest

from scripts import probe_api_health as probe


@pytest.mark.parametrize("origin", [
    "http://guard.example.org", "https://user:secret@guard.example.org", "https://guard.example.org/#/violations/1",
    "https://guard.example.org/api/health", "https://guard.example.org?", "https://guard.example.org:0",
])
def test_probe_rejects_origins_that_could_send_credentials_or_check_another_endpoint(origin):
    with pytest.raises(ValueError):
        probe.parse_origin(origin)


@pytest.mark.parametrize(("http_status", "body", "expected", "exit_code"), [
    (200, b'{"status":"ok","component":"api"}', "ok", 0),
    (200, b"<html>Other service</html>", "invalid_health_response", 1),
    (200, b'{"status":"ok","component":"worker"}', "invalid_health_response", 1),
    (200, b" " * (probe.MAX_RESPONSE_BYTES + 1), "invalid_health_response", 1),
    (308, b"", "http_status", 1),
    (502, b"", "http_status", 1),
])
def test_probe_reports_api_health_without_following_redirects(monkeypatch, capsys, http_status, body,
                                                             expected, exit_code):
    response = Mock(status=http_status)
    response.read.return_value = body
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client = Mock()
    client.getresponse.return_value = response
    connect = Mock(return_value=client)
    monkeypatch.setattr(probe.http.client, "HTTPSConnection", connect)

    assert probe.main(["https://guard.example.org:8443/"]) == exit_code
    assert json.loads(capsys.readouterr().out) == {
        "ok": exit_code == 0, "result": expected, "http_status": http_status,
    }
    assert connect.call_args.args == ("guard.example.org", 8443)
    assert connect.call_args.kwargs["context"].check_hostname
    assert connect.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED
    assert client.request.call_count == 1 and client.request.call_args.args == ("GET", "/api/health")
    client.close.assert_called_once()


@pytest.mark.parametrize(("error", "expected"), [
    (ssl.SSLCertVerificationError("private certificate detail"), "tls_error"),
    (ConnectionRefusedError("private socket detail"), "connection_error"),
])
def test_probe_reports_transport_failure_without_publishing_error_details(monkeypatch, capsys, error, expected):
    client = Mock()
    client.request.side_effect = error
    monkeypatch.setattr(probe.http.client, "HTTPSConnection", Mock(return_value=client))

    assert probe.main(["https://guard.example.org"]) == 1
    output = capsys.readouterr()
    assert not output.err
    assert json.loads(output.out) == {"ok": False, "result": expected, "http_status": None}
    client.close.assert_called_once()


def test_probe_can_check_journal_readiness_instead_of_process_liveness(monkeypatch, capsys):
    response = Mock(status=503)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client = Mock()
    client.getresponse.return_value = response
    monkeypatch.setattr(probe.http.client, "HTTPSConnection", Mock(return_value=client))

    assert probe.main(["https://guard.example.org", "--require-ready"]) == 1
    assert client.request.call_args.args == ("GET", "/api/ready")
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "result": "http_status", "http_status": 503,
    }


def test_probe_does_not_preserve_url_credentials_in_configuration_errors(capsys):
    with pytest.raises(SystemExit) as exit_info:
        probe.main(["https://operator:private-value@guard.example.org"])
    assert exit_info.value.code == 2
    assert "private-value" not in capsys.readouterr().err
