"""Check Yellow Line Guard HTTPS from an independent monitoring host."""
from __future__ import annotations

import argparse
import http.client
import json
import math
import ssl
from urllib.parse import urlsplit


MAX_RESPONSE_BYTES = 8192


def parse_origin(value: str) -> tuple[str, int]:
    if any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in value):
        raise ValueError("expected an HTTPS origin without credentials, query or fragment")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError("invalid HTTPS origin") from None
    if (url.scheme != "https" or not url.hostname or "@" in url.netloc or "%" in url.netloc
            or url.path not in ("", "/") or port == 0):
        raise ValueError("expected an HTTPS origin without credentials or a path")
    return url.hostname, port or 443


def check(host: str, port: int, timeout: float, context: ssl.SSLContext, *,
          require_ready: bool = False) -> tuple[str, int | None]:
    connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    try:
        connection.request("GET", "/api/ready" if require_ready else "/api/health", headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                return "http_status", response.status
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except ssl.SSLError:
        return "tls_error", None
    except (OSError, http.client.HTTPException, UnicodeError):
        return "connection_error", None
    finally:
        connection.close()
    if len(body) > MAX_RESPONSE_BYTES:
        return "invalid_health_response", 200
    try:
        health = json.loads(body)
    except (ValueError, RecursionError):
        return "invalid_health_response", 200
    if not isinstance(health, dict) or health.get("component") != "api" or health.get("status") != "ok":
        return "invalid_health_response", 200
    return "ok", 200


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="operator-facing HTTPS origin, e.g. https://guard.example.org")
    parser.add_argument("--timeout", type=float, default=5, help="network operation timeout in seconds (default: 5)")
    parser.add_argument("--ca-file", help="PEM trust bundle for a private certification authority")
    parser.add_argument("--require-ready", action="store_true", help="also require readable SQLite journals")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60:
        parser.error("--timeout must be greater than 0 and at most 60 seconds")
    try:
        host, port = parse_origin(args.origin)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        context = ssl.create_default_context(cafile=args.ca_file)
    except OSError:
        parser.error("could not load the requested TLS trust bundle")
    status, http_status = check(host, port, args.timeout, context, require_ready=args.require_ready)
    print(json.dumps({"ok": status == "ok", "result": status, "http_status": http_status}))
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
