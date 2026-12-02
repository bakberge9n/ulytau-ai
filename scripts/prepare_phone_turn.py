"""Generate private coturn and MediaMTX configs for directly routed public IPv4."""
from __future__ import annotations

import argparse
from ipaddress import IPv4Address, ip_address
import json
from pathlib import Path
import re
import secrets
import subprocess

from init_instance import create_env


TURN_FILENAME = "turnserver.private.conf"
MEDIA_FILENAME = "mediamtx.private.yml"
MEDIA_TEMPLATE = Path(__file__).with_name("mediamtx.phone.example.yml")


def public_ipv4(text: str) -> str:
    try:
        address = ip_address(text)
    except ValueError:
        raise ValueError("Specify an assigned public unicast IPv4 address") from None
    if not isinstance(address, IPv4Address) or not address.is_global or address.is_multicast or address.is_reserved:
        raise ValueError("Specify an assigned public unicast IPv4 address")
    return str(address)


def prepare(directory: Path, *, media_ip: str, turn_ip: str, turn_host: str,
            certificate: str, private_key: str, tls_port: int = 5349) -> None:
    media_ip, turn_ip = public_ipv4(media_ip), public_ipv4(turn_ip)
    turn_host = turn_host.rstrip(".").lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (len(turn_host) > 253 or not re.fullmatch(rf"(?:{label}\.)+[a-z]{{2,63}}", turn_host)
            or turn_host.rsplit(".", 1)[-1] in {"test", "invalid", "local", "localhost", "lan", "internal", "example"}):
        raise ValueError("Specify a public DNS name for the TURN certificate")
    if tls_port not in (443, 5349) or (tls_port == 443 and media_ip == turn_ip):
        raise ValueError("TURN/TLS on 443 requires a different public IPv4 from the web server")
    for path in (certificate, private_key):
        if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", path):
            raise ValueError("Use absolute Linux PEM paths without spaces")

    secret = secrets.token_urlsafe(48)
    turn = f"""# Private configuration. Do not commit.
listening-ip={turn_ip}
relay-ip={turn_ip}
listening-port=3478
tls-listening-port={tls_port}
min-port=49160
max-port=49287
realm={turn_host}
cert={certificate}
pkey={private_key}
use-auth-secret
static-auth-secret={secret}
fingerprint
no-cli
no-dtls
no-tlsv1
no-tlsv1_1
no-rfc5780
no-stun-backward-compatibility
no-tcp-relay
no-multicast-peers
denied-peer-ip=0.0.0.0-255.255.255.255
denied-peer-ip=::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff
allowed-peer-ip={media_ip}
total-quota=64
user-quota=4
max-bps=256000
"""
    ice = [
        {"url": f"turn:{turn_host}:3478?transport=udp"},
        {"url": f"turn:{turn_host}:3478?transport=tcp"},
        {"url": f"turns:{turn_host}:{tls_port}?transport=tcp"},
    ]
    for item in ice:
        item.update(username="AUTH_SECRET", password=secret, clientOnly=True)
    ice.insert(0, {"url": f"stun:{turn_host}:3478", "clientOnly": True})
    template = MEDIA_TEMPLATE.read_text(encoding="utf-8")
    # JSON flow values are a subset of YAML and safely quote the shared secret.
    media = re.sub(r"(?m)^webrtcLocalUDPAddress: .*", f"webrtcLocalUDPAddress: {media_ip}:8189", template)
    media = re.sub(r"(?m)^webrtcAdditionalHosts: .*", f"webrtcAdditionalHosts: [{media_ip}]", media)
    media = "# Private configuration. Do not commit.\n" + media + "webrtcICEServers2: " + json.dumps(ice) + "\n"

    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    written = []
    try:
        for name, content in ((TURN_FILENAME, turn), (MEDIA_FILENAME, media)):
            path = directory / name
            create_env(path, content)
            written.append(path)
    except BaseException:
        for path in written:
            path.unlink()
        directory.rmdir()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True, help="A new private output directory")
    parser.add_argument("--media-ip", required=True)
    parser.add_argument("--turn-ip", required=True)
    parser.add_argument("--turn-host", required=True)
    parser.add_argument("--certificate", required=True, help="Absolute Linux path to the PEM full chain")
    parser.add_argument("--private-key", required=True, help="Absolute Linux path to the PEM private key")
    parser.add_argument("--tls-port", type=int, choices=(443, 5349), default=5349)
    try:
        prepare(**vars(parser.parse_args()))
    except ValueError as exc:
        parser.exit(2, f"{exc}.\n")
    except (OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Cannot prepare private configuration ({type(exc).__name__}).\n")
    print("Two private configuration files created. No services started.")


if __name__ == "__main__":
    main()
