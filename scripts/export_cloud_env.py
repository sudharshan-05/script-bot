#!/usr/bin/env python3
"""Print the cloud environment block for the InstaBox (or any Docker host).

Reads your local ``.env`` and ``~/.agent-reach`` and prints every variable the
container needs, including ``AGENT_REACH_CONFIG_B64``: a gzip + base64 bundle
of the small Agent-Reach files that carry your X login (session cookies).

Nothing is written to disk, so no secret can land in a git-tracked file.

    python scripts/export_cloud_env.py              # full block with values
    python scripts/export_cloud_env.py --size-only  # sizes, no secret values
    python scripts/export_cloud_env.py --full       # add the browser profile
"""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import os
import secrets
import sys
import zipfile
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
CONFIG_HOME = Path.home() / ".agent-reach"

# Small files that restore the logged-in session; caches and binaries stay out.
MINIMAL_FILES = (
    "state.json",
    "browser/session.json",
    "browser/state.json",
)
PROFILE_FILES = (
    "browser/profile/Default/Preferences",
    "browser/profile/Default/Network/Cookies",
    "browser/profile/Local State",
)
ENV_KEYS = (
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)
# Optional keys copied as-is when they exist locally.
OPTIONAL_KEYS = (
    "TELEGRAM_CHAT_IDS",
    "DISCORD_WEBHOOK_URL",
)


def read_dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_PATH.exists():
        return values
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def build_bundle(relative_paths: Iterable[str]) -> tuple[bytes, list[tuple[str, int]]]:
    """Zip the wanted files, then gzip the zip: env vars have size limits."""
    buffer = io.BytesIO()
    included: list[tuple[str, int]] = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for relative in relative_paths:
            path = CONFIG_HOME / relative
            if not path.is_file():
                continue
            archive.write(path, arcname=relative)
            included.append((relative, path.stat().st_size))
    raw = buffer.getvalue()
    compressed = gzip.compress(raw, compresslevel=9)
    return compressed, included


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the cloud env block.")
    parser.add_argument("--size-only", action="store_true", help="hide secret values")
    parser.add_argument("--full", action="store_true", help="include the browser profile files")
    args = parser.parse_args(argv)

    dotenv = read_dotenv()
    values = {key: os.environ.get(key) or dotenv.get(key, "") for key in ENV_KEYS}
    pin = os.environ.get("APP_RUN_PIN") or dotenv.get("APP_RUN_PIN") or f"{secrets.randbelow(900_000) + 100_000}"

    wanted = list(MINIMAL_FILES) + (list(PROFILE_FILES) if args.full else [])
    bundle, included = build_bundle(wanted)
    encoded = base64.b64encode(bundle).decode("ascii")

    missing = [key for key, value in values.items() if not value]
    if not included:
        print(f"warning: no Agent-Reach files found under {CONFIG_HOME}", file=sys.stderr)

    lines = [
        "# Cloud environment variables - save as ~/reel-desk/.env on the VM.",
        "# Do not commit this output anywhere.",
        f"# Agent-Reach bundle: {len(included)} file(s), {len(bundle) / 1024:.1f} KB gzip, "
        f"{len(encoded) / 1024:.1f} KB base64",
    ]
    for name, size in included:
        lines.append(f"#   {name} ({size / 1024:.1f} KB)")
    if len(encoded) > 32_000:
        lines.append("# warning: the bundle is large; use the default minimal set if a host rejects it")

    display = (lambda value: "***set***" if value else "***MISSING***") if args.size_only else (lambda value: value)

    for key in ENV_KEYS:
        lines.append(f"{key}={display(values[key])}")
    for key in OPTIONAL_KEYS:
        value = os.environ.get(key) or dotenv.get(key, "")
        if value:
            lines.append(f"{key}={display(value)}")
    # Command allowlist: explicit TELEGRAM_CHAT_IDS, else the delivery chat.
    chat_ids = os.environ.get("TELEGRAM_CHAT_IDS") or dotenv.get("TELEGRAM_CHAT_IDS") or values["TELEGRAM_CHAT_ID"]
    lines.append(f"TELEGRAM_CHAT_IDS={display(chat_ids)}")
    lines.append(f"APP_RUN_PIN={display(pin)}")
    lines.append("DATA_DIR=/data")
    lines.append("# Set this after `instabox port publish` so the Telegram webhook registers:")
    lines.append("PUBLIC_DASHBOARD_URL=")
    lines.append("# PORT is provided by the host; leave it unset.")
    lines.append(f"AGENT_REACH_CONFIG_B64={display(encoded)}")

    print("\n".join(lines))

    if missing:
        print(f"\nwarning: missing from .env/environment: {', '.join(missing)}", file=sys.stderr)
    if not args.size_only:
        print("\n# Save APP_RUN_PIN - it is the only key that can start a run.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
