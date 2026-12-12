#!/usr/bin/env python3
"""Telegram transport for the dashboard Run Manager.

`app/server.py` owns the command logic and the run manager. This module owns
only the Bot API: the chat allowlist, the short `update_id` dedupe window, the
webhook helpers and the local long-polling loop.

No new dependency is needed: calls use urllib in a worker thread, so the event
loop never blocks.

Environment:
    TELEGRAM_BOT_TOKEN       BotFather token (required for any Telegram work)
    TELEGRAM_CHAT_IDS        Comma/space separated allowlist of chat IDs
    TELEGRAM_CHAT_ID         Fallback allowlist when TELEGRAM_CHAT_IDS is unset
    TELEGRAM_WEBHOOK_SECRET  Optional fixed webhook secret; derived from the
                             token when unset
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Awaitable, Callable

log = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/{method}"
DEDUPE_WINDOW = 60.0
MAX_MESSAGE = 4000


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def token() -> str | None:
    value = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    return value or None


def allowed_chat_ids() -> set[str]:
    """Chats that may run commands: TELEGRAM_CHAT_IDS, else TELEGRAM_CHAT_ID."""
    raw = os.environ.get("TELEGRAM_CHAT_IDS") or os.environ.get("TELEGRAM_CHAT_ID") or ""
    return {part for part in re.split(r"[\s,;]+", raw.strip()) if part}


def is_allowed_chat(chat_id: str | int | None) -> bool:
    if chat_id is None:
        return False
    allowed = allowed_chat_ids()
    return bool(allowed) and str(chat_id) in allowed


def webhook_secret() -> str:
    """A stable secret derived from the bot token, or the explicit override."""
    explicit = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if explicit:
        return explicit
    secret = token() or ""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Bot API
# --------------------------------------------------------------------------- #
def _call_sync(method: str, payload: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
    bot_token = token()
    if not bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    data = None
    if payload:
        data = urllib.parse.urlencode({k: str(v) for k, v in payload.items()}).encode("utf-8")
    request = urllib.request.Request(
        API.format(token=bot_token, method=method),
        data=data,
        method="POST" if data else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} HTTP {exc.code}: {body[:200]}") from None
    try:
        result = json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(f"{method} returned non-JSON: {body[:120]}") from None
    if not result.get("ok"):
        raise RuntimeError(f"{method} failed: {str(result.get('description'))[:200]}")
    return result


async def api_call(method: str, payload: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
    return await asyncio.to_thread(_call_sync, method, payload, timeout)


def _chunks(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """Split on newlines, then hard-split, so no message is rejected for size."""
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        chunks.append(current)
    return chunks


async def send_message(chat_id: str | int, text: str, **extra: Any) -> None:
    for chunk in _chunks(text):
        await api_call(
            "sendMessage",
            {
                "chat_id": str(chat_id),
                "text": chunk,
                "disable_web_page_preview": "true",
                **extra,
            },
        )


async def set_webhook(url: str, secret: str) -> bool:
    try:
        result = await api_call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret,
                "allowed_updates": json.dumps(["message"]),
                "drop_pending_updates": "true",
            },
        )
    except Exception as exc:  # noqa: BLE001 - boot must not fail on Telegram
        log.warning("setWebhook failed: %s", exc)
        return False
    log.info("setWebhook ok: %s", result.get("description") or url)
    return True


async def delete_webhook() -> bool:
    try:
        await api_call("deleteWebhook", {"drop_pending_updates": "true"})
        return True
    except Exception as exc:  # noqa: BLE001 - offline dev is normal
        log.warning("deleteWebhook failed: %s", exc)
        return False


# --------------------------------------------------------------------------- #
# Dedupe and polling
# --------------------------------------------------------------------------- #
class UpdateDedupe:
    """Remember recent update_ids so Telegram retries never double-run."""

    def __init__(self, window: float = DEDUPE_WINDOW) -> None:
        self.window = window
        self._seen: dict[int, float] = {}
        self._lock = threading.Lock()

    def first_seen(self, update_id: Any) -> bool:
        try:
            key = int(update_id)
        except (TypeError, ValueError):
            return True  # no id: nothing to compare, let the handler decide
        now = time.monotonic()
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if now - v < self.window}
            if key in self._seen:
                return False
            self._seen[key] = now
            return True


dedupe = UpdateDedupe()


async def poll_forever(handler: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    """Long-poll getUpdates until the task is cancelled at shutdown."""
    offset: int | None = None
    log.info("Telegram polling started")
    while True:
        payload: dict[str, Any] = {"timeout": 25, "allowed_updates": json.dumps(["message"])}
        if offset is not None:
            payload["offset"] = offset
        try:
            result = await api_call("getUpdates", payload, timeout=40)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - network blips are normal
            log.warning("getUpdates failed (%s); retrying in 5s", exc)
            await asyncio.sleep(5)
            continue
        for update in result.get("result") or []:
            try:
                offset = int(update.get("update_id")) + 1
            except (TypeError, ValueError):
                pass
            try:
                await handler(update)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad update must not stop polling
                log.exception("update %s failed", update.get("update_id"))
