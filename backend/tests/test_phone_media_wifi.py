from pathlib import Path

import pytest

from scripts import start_phone_media_wifi as wifi


@pytest.mark.parametrize("query_error", [None, wifi.subprocess.TimeoutExpired("powershell", 12)])
def test_wifi_address_change_rebinds_broker_without_reusing_stale_ip(monkeypatch, query_error):
    addresses = iter(["192.168.1.20", query_error or "192.168.1.20", None, "192.168.8.40"])
    started = []
    stopped = []

    class Broker:
        def __init__(self, args, *, env, creationflags):
            assert args == [Path("mediamtx.exe"), Path("mediamtx.yml")]
            self.host = env["MTX_WEBRTCADDITIONALHOSTS"]
            assert env["MTX_WEBRTCLOCALUDPADDRESS"] == env["MTX_WEBRTCLOCALTCPADDRESS"] == f"{self.host}:8189"
            assert env["MTX_WEBRTCIPSFROMINTERFACES"] == "false"
            started.append(self.host)

        def poll(self):
            return None

        def terminate(self):
            stopped.append(self.host)

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(wifi.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(wifi.subprocess, "Popen", Broker)
    monkeypatch.setattr(wifi.time, "sleep", lambda _: None)

    def get_address():
        address = next(addresses)
        if isinstance(address, Exception):
            assert started == ["192.168.1.20"] and stopped == []
            raise address
        return address

    with pytest.raises(StopIteration):
        wifi.watch(Path("mediamtx.exe"), Path("mediamtx.yml"), 8189, get_address)

    assert started == stopped == ["192.168.1.20", "192.168.8.40"]
