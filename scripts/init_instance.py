"""Create fresh installation secrets without printing or replacing credentials."""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def validate_public_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(c.isspace() for c in value)):
            raise ValueError
    except ValueError:
        raise ValueError("Public URL must be an http(s) origin/path without credentials, query or fragment") from None
    return value.rstrip("/")


def _restrict_windows_file(path: Path) -> None:
    """Restrict the empty new file before any secret bytes are written."""
    system32 = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"
    whoami = subprocess.run([str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
                            check=True, capture_output=True)
    # The account name may use a locale-specific console encoding. We only need
    # the ASCII SID column; replacement decoding preserves that column reliably.
    rows = list(csv.reader(whoami.stdout.decode("utf-8", errors="replace").splitlines()))
    sid = rows[0][-1] if rows else ""
    if not re.fullmatch(r"S-\d+(?:-\d+)+", sid):
        raise OSError("Could not resolve the Windows account SID")
    subprocess.run([str(system32 / "icacls.exe"), str(path), "/inheritance:r",
                    "/grant:r", f"*{sid}:F", "/Q"],
                   check=True, capture_output=True)


def create_env(path: Path, content: str) -> None:
    # O_EXCL refuses existing files and symlinks, including dangling symlinks.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        if os.name == "nt":
            _restrict_windows_file(path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            fd = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        path.unlink(missing_ok=True)
        raise


def initialize(directory: Path, public_url: str) -> Path:
    public_url = validate_public_url(public_url)
    directory = directory.expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    env_path = directory / ".env"
    if env_path.exists() or env_path.is_symlink():
        raise FileExistsError(".env already exists; existing credentials were preserved")
    for relative in ("data/frames", "data/runtime", "models", "config"):
        (directory / relative).mkdir(parents=True, exist_ok=True)
    cfg_path = directory / "config" / "settings.json"
    if not cfg_path.exists():
        settings = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        # A reused template must not clone another installation's login accounts.
        # Existing destination configuration is preserved by the branch above.
        settings.pop("accounts", None)
        settings.setdefault("notifications", {}).update(telegram_enabled=False, email_enabled=False,
                                                        gmail_enabled=False, whatsapp_enabled=False)
        # A fresh customer camera has no measured geometry yet. Example or
        # developer polygons must never authorize events at an installation.
        settings["zones"] = []
        with cfg_path.open("x", encoding="utf-8") as output:
            json.dump(settings, output, ensure_ascii=False, indent=2)
            output.write("\n")
    values = {
        "ULYTAU_ENV": "production",
        "ULYTAU_SECRET": secrets.token_urlsafe(48),
        "ULYTAU_OPERATOR_PW": secrets.token_urlsafe(24),
        "ULYTAU_ADMIN_PW": secrets.token_urlsafe(24),
        "ULYTAU_INSPECTOR_PW": secrets.token_urlsafe(24),
        "ULYTAU_PUBLIC_URL": public_url,
        "ULYTAU_CONFIG": "config/settings.json",
        "ULYTAU_DB": "data/ulytau.db",
        "ULYTAU_FRAMES": "data/frames",
        "ULYTAU_RUNTIME": "data/runtime",
        "ULYTAU_MODELS": "models",
        "ULYTAU_MAX_WORKERS": "4",
        "CAM01_SOURCE": "",
        "CAM02_SOURCE": "",
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
        "SMTP_PASSWORD": "",
        "GMAIL_USERNAME": "",
        "GMAIL_APP_PASSWORD": "",
        "WHATSAPP_ACCESS_TOKEN": "",
        "WHATSAPP_PHONE_NUMBER_ID": "",
        "WHATSAPP_API_VERSION": "",
    }
    content = "# PRIVATE installation credentials. Do not commit, paste or share this file.\n"
    content += "# Passwords are random; read them locally with an editor and store securely.\n"
    content += "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"
    create_env(env_path, content)
    return env_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=PROJECT_ROOT,
                        help="Instance directory, defaults to the repository root")
    parser.add_argument("--public-url", default="http://127.0.0.1:8000",
                        help="Operator-facing URL used in links, without secrets")
    args = parser.parse_args(argv)
    try:
        result = initialize(args.directory, args.public_url)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if isinstance(exc, FileExistsError):
            parser.exit(2, "STOP: .env already exists; nothing was overwritten.\n")
        parser.exit(2, f"STOP: Instance initialization failed ({type(exc).__name__}). Check path, URL and permissions.\n")
    print(f"Created private configuration: {result}")
    print("Read role passwords locally; do not paste the file into chats, reports or Git.")
    print("External channels remain disabled in newly created settings. Configure cameras before running workers.")
    print("Fresh installations have no zones. Draw and save zones on the actual camera preview before processing events.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
