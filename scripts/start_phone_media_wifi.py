"""Keep the phone media broker on the active Windows Wi-Fi IPv4 address."""
import argparse
import ipaddress
import os
from pathlib import Path
import subprocess
import time


WIFI_ADDRESSES = r"""
$ErrorActionPreference = 'Stop'
$adapters = Get-NetAdapter -Physical | Where-Object {
    $_.Status -eq 'Up' -and $_.PhysicalMediaType -match '802\.11' -and
    (!$env:YLG_WIFI_INTERFACE_ALIAS -or $_.Name -eq $env:YLG_WIFI_INTERFACE_ALIAS)
}
foreach ($adapter in $adapters) {
    Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.AddressState -eq 'Preferred' -and !$_.SkipAsSource -and $_.IPAddress -notlike '169.254.*' } |
        Select-Object -ExpandProperty IPAddress
}
"""


def wifi_address(alias):
    output = subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WIFI_ADDRESSES],
        env={**os.environ, "YLG_WIFI_INTERFACE_ALIAS": alias}, timeout=12,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    addresses = {str(ipaddress.IPv4Address(line.strip())) for line in output.decode("ascii").splitlines() if line.strip()}
    return addresses.pop() if len(addresses) == 1 else None


def stop(broker):
    if broker is None or broker.poll() is not None:
        return
    broker.terminate()
    try:
        broker.wait(timeout=5)
    except subprocess.TimeoutExpired:
        broker.kill()
        broker.wait(timeout=5)


def watch(binary, config, ice_port, get_address):
    broker = None
    last_address = ""
    try:
        while True:
            try:
                address = get_address()
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                # A failed OS query is not evidence that the Wi-Fi address changed.
                address = last_address
                print("Wi-Fi address query failed; retaining current MediaMTX binding and retrying.", flush=True)
            if address != last_address:
                stop(broker)
                broker = None
                last_address = address
                if address:
                    listener = f"{address}:{ice_port}"
                    env = dict(os.environ, MTX_WEBRTCIPSFROMINTERFACES="false", MTX_WEBRTCADDITIONALHOSTS=address,
                               MTX_WEBRTCLOCALUDPADDRESS=listener, MTX_WEBRTCLOCALTCPADDRESS=listener)
                    broker = subprocess.Popen([binary, config], env=env, creationflags=subprocess.CREATE_NO_WINDOW)
                    print(f"MediaMTX ICE address: {address}", flush=True)
                else:
                    print("Waiting for one Wi-Fi IPv4 address. Select an adapter with --interface-alias if needed.",
                          flush=True)
            if broker is not None and broker.poll() is not None:
                raise RuntimeError(f"MediaMTX exited with code {broker.returncode}")
            time.sleep(3)
    finally:
        stop(broker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mediamtx", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("mediamtx.phone.example.yml"))
    parser.add_argument("--interface-alias", default="")
    parser.add_argument("--ice-port", type=int, default=8189)
    args = parser.parse_args()
    if os.name != "nt" or not 1 <= args.ice_port <= 65535:
        parser.error("Windows and an ICE port between 1 and 65535 are required")
    try:
        watch(args.mediamtx.resolve(strict=True), args.config.resolve(strict=True), args.ice_port,
              lambda: wifi_address(args.interface_alias))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
