#!/usr/bin/env python3
"""Container boot step: restore the browser session and prepare DATA_DIR.

Two jobs, both idempotent:

1. If AGENT_REACH_CONFIG_B64 is set, decode that zip into ``~/.agent-reach`` so
   the logged-in X session works in the cloud. Nothing secret is baked into the
   image or the repo; the value comes from the host's env settings.
2. Make sure DATA_DIR/{data/raw,data/context,outputs,logs} and history.json
   exist, so a fresh volume works on the first request.

Run by the Dockerfile before Uvicorn:

    python app/startup.py
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser().resolve()
CONFIG_HOME = Path.home() / ".agent-reach"


def log(message: str) -> None:
    print(f"[startup] {message}", flush=True)


def hydrate_agent_reach() -> None:
    encoded = os.environ.get("AGENT_REACH_CONFIG_B64", "").strip()
    if not encoded:
        log("AGENT_REACH_CONFIG_B64 is not set; keeping any existing ~/.agent-reach")
        return

    try:
        archive = base64.b64decode(encoded, validate=False)
        # export_cloud_env.py gzips the zip to fit env-var size limits.
        if archive[:2] == b"\x1f\x8b":
            archive = gzip.decompress(archive)
        bundle = zipfile.ZipFile(io.BytesIO(archive))
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        log(f"AGENT_REACH_CONFIG_B64 is not a valid base64 zip ({exc}); skipping")
        return

    CONFIG_HOME.mkdir(parents=True, exist_ok=True)
    root = CONFIG_HOME.resolve()
    restored = 0
    with bundle:
        for member in bundle.infolist():
            target = (CONFIG_HOME / member.filename).resolve()
            # Never let an archive entry escape ~/.agent-reach.
            if root != target and root not in target.parents:
                log(f"skipped unsafe path {member.filename!r}")
                continue
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)
            restored += 1

    for name in ("config.yaml", "config.json", "state.json"):
        path = CONFIG_HOME / name
        if path.exists():
            try:
                path.chmod(0o600)
            except OSError:
                pass
    log(f"restored {restored} file(s) into {CONFIG_HOME}")


WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def strip_machine_paths() -> None:
    """Drop a laptop's absolute paths from the hydrated Agent-Reach state.

    session.json (cookies) works on any platform, but browser/state.json also
    records the laptop's Chromium executable and Python launcher. On Linux
    those paths do not exist, so every X call fails with NEED_SETUP. Removing
    them makes Agent-Reach detect the container's own browser again.
    """
    browser_state = CONFIG_HOME / "browser" / "state.json"
    removed: list[str] = []
    if browser_state.exists():
        try:
            data = json.loads(browser_state.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            machine_keys = (
                "executable", "launcher_python", "profile_backup", "started_at",
                "running_backend", "opencli_context", "restored_cookies",
                "fallback_reason", "pid", "port", "cdp_port",
            )
            for key in machine_keys:
                if key in data:
                    data.pop(key)
                    removed.append(key)
            for key, value in list(data.items()):
                if isinstance(value, str) and WINDOWS_PATH.match(value):
                    data.pop(key)
                    removed.append(key)
            browser_state.write_text(json.dumps(data), encoding="utf-8")

    # The top-level state records skill links to other agents and owned paths;
    # both are machine-specific and unused in the container.
    root_state = CONFIG_HOME / "state.json"
    if root_state.exists():
        try:
            root = json.loads(root_state.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            root = None
        if isinstance(root, dict):
            if root.pop("skill", None) is not None:
                removed.append("skill")
            owned = root.get("owned_paths")
            if isinstance(owned, dict):
                for key in list(owned):
                    if WINDOWS_PATH.match(key) or "/" not in key:
                        owned.pop(key, None)
            root_state.write_text(json.dumps(root), encoding="utf-8")

    log(f"machine-specific state removed: {', '.join(sorted(set(removed))) or 'none'}")


def prepare_data_dir() -> None:
    for folder in (
        DATA_DIR / "data" / "raw",
        DATA_DIR / "data" / "context",
        DATA_DIR / "outputs",
        DATA_DIR / "logs",
    ):
        folder.mkdir(parents=True, exist_ok=True)

    history = DATA_DIR / "data" / "history.json"
    if not history.exists():
        history.write_text("[]", encoding="utf-8")
        log(f"created {history}")
    else:
        try:
            json.loads(history.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            history.write_text("[]", encoding="utf-8")
            log(f"reset corrupt {history}")

    writable = os.access(DATA_DIR, os.W_OK)
    log(f"data dir {DATA_DIR} ({'writable' if writable else 'NOT WRITABLE'})")

    agent_reach = shutil.which("agent-reach")
    log(f"agent-reach CLI: {agent_reach or 'not found on PATH'}")


def main() -> int:
    log("preparing cloud boot")
    hydrate_agent_reach()
    strip_machine_paths()
    prepare_data_dir()
    if not os.environ.get("LLM_API_KEY"):
        log("warning: LLM_API_KEY is not set; triage and write will fail")
    return 0


if __name__ == "__main__":
    sys.exit(main())
