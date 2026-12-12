#!/usr/bin/env python3
"""Cloud web app for the Tech News & Reel Script agent.

One FastAPI process does four things:

* serves the dashboard and its static assets at `/`,
* runs the existing CLI pipeline (collect -> triage -> write -> deliver) as
  child processes, one run at a time,
* streams every stage change and log line to browsers over SSE,
* keeps the daily 1:00 PM IST schedule inside the app (APScheduler), so the
  cloud deployment needs no Task Scheduler.

The CLI scripts are unchanged in behaviour: they read and write the same files
under DATA_DIR. Anyone with the URL can browse; only a caller that sends the
correct X-Run-Pin may start a run or flip the schedule.

Local run:  uvicorn app.server:app --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from app import telegram_bot
except ImportError:  # `python app/server.py` puts app/ on sys.path, not the root
    import telegram_bot

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "app" / "static"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SCHEDULE_TIME = "13:00"
SCHEDULE_TZ = "Asia/Kolkata"
TOTAL_STAGES = ("collecting", "triaging", "writing", "delivering")


# --------------------------------------------------------------------------- #
# Environment (shell wins over .env, which is what cloud dashboards set)
# --------------------------------------------------------------------------- #
def _read_dotenv() -> None:
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value and not os.environ.get(key.strip()):
            os.environ[key.strip()] = value


_read_dotenv()

DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser().resolve()
RAW_DIR = DATA_DIR / "data" / "raw"
CONTEXT_DIR = DATA_DIR / "data" / "context"
HISTORY_PATH = DATA_DIR / "data" / "history.json"
OUTPUT_DIR = DATA_DIR / "outputs"
LOG_DIR = DATA_DIR / "logs"
SCHEDULE_PATH = DATA_DIR / "schedule_state.json"

log = logging.getLogger("app")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")


def setting(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key) or default


# Public https URL of this app; also the base for the Telegram webhook.
PUBLIC_DASHBOARD_URL = (setting("PUBLIC_DASHBOARD_URL") or "").rstrip("/")
telegram_mode = "disabled"


# --------------------------------------------------------------------------- #
# Event hub: one fan-out queue per browser plus a replay buffer
# --------------------------------------------------------------------------- #
class Hub:
    """Thread-safe bridge between the pipeline thread and SSE clients."""

    def __init__(self) -> None:
        self.clients: set[asyncio.Queue[dict[str, Any]]] = set()
        self.history: deque[dict[str, Any]] = deque(maxlen=600)
        self.seq = 0
        self.loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()

    def publish(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.seq += 1
            event = {
                "seq": self.seq,
                "ts": datetime.now(timezone.utc).isoformat(),
                **event,
            }
            self.history.append(event)
        if self.loop is not None:
            for queue in list(self.clients):
                try:
                    self.loop.call_soon_threadsafe(queue.put_nowait, event)
                except RuntimeError:  # loop closed during shutdown
                    pass
        return event


hub = Hub()

# --------------------------------------------------------------------------- #
# Run manager: a single lock shared by the UI, the schedule and mid-run joins
# --------------------------------------------------------------------------- #
state_lock = threading.Lock()
state: dict[str, Any] = {
    "running": False,
    "stage": "idle",
    "message": "Ready",
    "run_id": 0,
    "started_at": None,
    "finished_at": None,
    "sources_done": 0,
    "sources_total": 0,
    "date": None,
    "error": None,
    "trigger": None,
}


def snapshot() -> dict[str, Any]:
    with state_lock:
        current = dict(state)
    if current["started_at"] and not current["finished_at"]:
        try:
            started = datetime.fromisoformat(current["started_at"])
            current["elapsed_s"] = round((datetime.now(timezone.utc) - started).total_seconds(), 1)
        except ValueError:
            current["elapsed_s"] = None
    return current


def _set_state(**changes: Any) -> dict[str, Any]:
    with state_lock:
        state.update(changes)
        return dict(state)


def _stage(name: str, message: str) -> None:
    _set_state(stage=name, message=message)
    hub.publish({"type": "stage", "stage": name, "message": message})


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["DATA_DIR"] = str(DATA_DIR)
    return env


COLLECT_PROGRESS = re.compile(r"^\[(\d+)/(\d+)\]\s+(\S+)")


def _stream_step(argv: list[str], stage: str, banner: str) -> int:
    """Run one pipeline step, republishing each output line as an SSE event."""
    _stage(stage, banner)
    hub.publish({"type": "log", "stage": stage, "line": f"$ {sys.executable} {' '.join(argv)}"})
    try:
        proc = subprocess.Popen(
            [sys.executable, *argv],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_child_env(),
        )
    except OSError as exc:
        hub.publish({"type": "log", "stage": stage, "line": f"could not start: {exc}"})
        return 1

    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        hub.publish({"type": "log", "stage": stage, "line": line})
        match = COLLECT_PROGRESS.match(line.strip())
        if match and stage == "collecting":
            done, total, source = int(match.group(1)), int(match.group(2)), match.group(3)
            _set_state(sources_done=done, sources_total=total)
            hub.publish(
                {
                    "type": "progress",
                    "stage": stage,
                    "done": done,
                    "total": total,
                    "source": source,
                    "message": f"Collecting {done}/{total} sources - {source}",
                }
            )
    return proc.wait()


def _pipeline(run_id: int, options: dict[str, bool]) -> None:
    """The whole run, in one background thread (subprocesses do the work)."""
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _set_state(date=date_str)
    try:
        if options["skip_collect"]:
            hub.publish({"type": "log", "stage": "collecting", "line": "collect skipped (reusing today's raw file)"})
            _stage("triaging", "Reusing today's collected data")
        else:
            code = _stream_step(["scripts/collect.py"], "collecting", "Collecting 0/? sources")
            if code != 0:
                raise RuntimeError(f"collect failed (exit {code})")

        if _stream_step(["scripts/triage.py", "--date", date_str], "triaging", "Triaging and ranking stories") != 0:
            raise RuntimeError("triage failed")

        if _stream_step(["scripts/write.py", "--date", date_str], "writing", "Writing Reel scripts") != 0:
            raise RuntimeError("write failed")

        if options["send_telegram"]:
            code = _stream_step(
                ["scripts/run_daily.py", "--deliver-only", "--date", date_str],
                "delivering",
                "Delivering to Telegram",
            )
            if code != 0:
                raise RuntimeError(f"delivery failed (exit {code})")
        else:
            hub.publish({"type": "log", "stage": "delivering", "line": "Telegram delivery disabled for this run"})

        _set_state(stage="done", message="Run complete", finished_at=_now(), error=None)
        hub.publish({"type": "done", "stage": "done", "date": date_str, "run_id": run_id})
    except Exception as exc:  # noqa: BLE001 - the UI must always get a terminal event
        log.exception("run %s failed", run_id)
        _set_state(stage="error", message=str(exc), finished_at=_now(), error=str(exc))
        hub.publish({"type": "error", "stage": "error", "message": str(exc), "run_id": run_id})
    finally:
        _set_state(running=False)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def start_run(options: dict[str, bool], trigger: str = "manual") -> tuple[bool, str]:
    """Claim the single-run lock and start the pipeline, or report why not."""
    with state_lock:
        if state["running"]:
            return False, "A run is already in progress"
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        output_path = OUTPUT_DIR / f"{date_str}.md"
        if not options["force"] and output_path.exists() and output_path.stat().st_size > 0:
            hub.publish(
                {
                    "type": "log",
                    "stage": state["stage"],
                    "line": f"Already generated today's output (outputs/{output_path.name}). "
                    "Enable Force Fresh Run to regenerate.",
                }
            )
            return False, f"Already generated for {date_str}. Enable Force Fresh Run to re-run."
        state.update(
            running=True,
            stage="collecting" if not options["skip_collect"] else "triaging",
            message="Starting run",
            run_id=state["run_id"] + 1,
            started_at=_now(),
            finished_at=None,
            sources_done=0,
            sources_total=0,
            date=date_str,
            error=None,
            trigger=trigger,
        )
        run_id = state["run_id"]

    hub.publish(
        {
            "type": "start",
            "stage": "starting",
            "run_id": run_id,
            "date": date_str,
            "trigger": trigger,
            "options": options,
            "message": "Run started",
        }
    )
    thread = threading.Thread(target=_pipeline, args=(run_id, options), name=f"pipeline-{run_id}", daemon=True)
    thread.start()
    return True, f"Run {run_id} started"


# --------------------------------------------------------------------------- #
# Telegram commands (webhook in the cloud, long polling locally)
# --------------------------------------------------------------------------- #
def _dashboard_link() -> str:
    return PUBLIC_DASHBOARD_URL or "the dashboard (PUBLIC_DASHBOARD_URL is not set)"


def _load_delivery_module():
    """Reuse the CLI delivery formatting so /latest matches the daily messages."""
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import run_daily

    return run_daily


def _latest_output_date() -> str | None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if (OUTPUT_DIR / f"{today}.md").exists():
        return today
    for row in available_dates():
        if row["scripts"]:
            return row["date"]
    return None


async def _send_latest_scripts(chat_id: str) -> None:
    """Send today's saved scripts; no scraping and no new run."""
    date_str = _latest_output_date()
    if not date_str:
        await telegram_bot.send_message(chat_id, "No scripts yet. Send /start and I will run the research now.")
        return
    try:
        delivery = await asyncio.to_thread(_load_delivery_module)
        messages = await asyncio.to_thread(delivery._build_messages, date_str)
    except Exception as exc:  # noqa: BLE001 - the chat must always get an answer
        log.exception("could not read latest scripts")
        await telegram_bot.send_message(chat_id, f"Could not read the scripts for {date_str}: {exc}")
        return
    if not messages:
        await telegram_bot.send_message(
            chat_id, f"outputs/{date_str}.md has no scripts yet. Send /start to run the agent."
        )
        return
    bot_token = setting("TELEGRAM_BOT_TOKEN") or ""
    sent = 0
    for message in messages:
        for chunk in delivery.chunk_text(message, delivery.TELEGRAM_LIMIT)[: delivery.MAX_CHUNKS]:
            await asyncio.to_thread(delivery.send_telegram, bot_token, chat_id, chunk)
            sent += 1
            await asyncio.sleep(0.3)
    log.info("telegram /latest sent %s part(s) for %s to %s", sent, date_str, chat_id)


async def handle_telegram_update(update: dict[str, Any]) -> None:
    """Dispatch one Telegram update. Unauthorized chats get a fixed reply."""
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    if not text.startswith("/"):
        return

    # Telegram retries an update when the webhook is slow; never run twice.
    if not telegram_bot.dedupe.first_seen(update.get("update_id")):
        log.info("duplicate update_id %s ignored", update.get("update_id"))
        return

    command = text.split()[0].split("@")[0].lower()
    if not telegram_bot.is_allowed_chat(chat_id):
        log.warning("telegram %s from unauthorized chat %s", command, chat_id)
        await telegram_bot.send_message(
            chat_id if chat_id is not None else "0",
            f"Unauthorized chat. Ask the owner to add your chat ID ({chat_id if chat_id is not None else 'unknown'}).",
        )
        return

    chat_key = str(chat_id)
    if command == "/start":
        current = snapshot()
        if current["running"]:
            await telegram_bot.send_message(
                chat_key,
                f"⏳ A run is already active ({current['stage']}). Watch live: {_dashboard_link()}",
            )
            return
        await telegram_bot.send_message(
            chat_key,
            f"🔍 Starting fresh tech & AI research now. Watch live: {_dashboard_link()}\n"
            "I'll drop the Reel scripts here in ~4–5 minutes.",
        )
        started, detail = await asyncio.to_thread(
            start_run,
            {"force": True, "skip_collect": False, "send_telegram": True},
            "telegram",
        )
        log.info("telegram /start from %s: %s (%s)", chat_key, "started" if started else "skipped", detail)
        if not started:
            await telegram_bot.send_message(chat_key, f"Could not start the run: {detail}")
        return

    if command == "/latest":
        await _send_latest_scripts(chat_key)
        return

    if command == "/status":
        current = snapshot()
        if current["running"]:
            state_text = f"running — {current['stage']} ({current['message']})"
        elif current.get("stage") == "error":
            state_text = f"idle (last run failed: {current.get('error')})"
        else:
            state_text = "idle"
        last_date = next((row["date"] for row in available_dates() if row["scripts"]), None)
        if not last_date and current.get("date"):
            last_date = current["date"]
        await telegram_bot.send_message(
            chat_key,
            f"Status: {state_text}\nLast run: {last_date or 'none yet'}\nDashboard: {_dashboard_link()}",
        )
        return


_background_tasks: set[asyncio.Task[Any]] = set()


def _spawn(coro) -> None:
    """Run a coroutine in the background and keep a strong reference to it."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _start_telegram() -> asyncio.Task[Any] | None:
    """Webhook when the dashboard has a public https URL, else long polling."""
    global telegram_mode
    if not setting("TELEGRAM_BOT_TOKEN"):
        telegram_mode = "disabled"
        log.info("Telegram listener: disabled (TELEGRAM_BOT_TOKEN is not set)")
        return None
    if PUBLIC_DASHBOARD_URL.startswith("https://"):
        ok = await telegram_bot.set_webhook(
            f"{PUBLIC_DASHBOARD_URL}/api/telegram/webhook", telegram_bot.webhook_secret()
        )
        if ok:
            telegram_mode = "webhook"
            log.info("Telegram listener: webhook -> %s/api/telegram/webhook", PUBLIC_DASHBOARD_URL)
            return None
        log.warning("Telegram webhook registration failed; falling back to polling")
        await telegram_bot.delete_webhook()
    else:
        # A leftover webhook would swallow getUpdates, so clear it first.
        await telegram_bot.delete_webhook()
    telegram_mode = "polling"
    log.info("Telegram listener: polling (PUBLIC_DASHBOARD_URL is not https)")
    return asyncio.create_task(telegram_bot.poll_forever(handle_telegram_update), name="telegram-poll")


# --------------------------------------------------------------------------- #
# In-app scheduler (1:00 PM IST, persisted toggle)
# --------------------------------------------------------------------------- #
def _load_schedule() -> dict[str, Any]:
    enabled = True
    if SCHEDULE_PATH.exists():
        try:
            data = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
            enabled = bool(data.get("enabled", True))
        except json.JSONDecodeError:
            log.warning("schedule_state.json is unreadable; defaulting to enabled")
    return {"enabled": enabled}


def _save_schedule(enabled: bool) -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "enabled": enabled,
        "time": SCHEDULE_TIME,
        "timezone": SCHEDULE_TZ,
        "updated_at": _now(),
    }
    SCHEDULE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _scheduled_run() -> None:
    log.info("schedule fired: %s %s", SCHEDULE_TIME, SCHEDULE_TZ)
    started, message = start_run(
        {"force": False, "skip_collect": False, "send_telegram": True}, trigger="schedule"
    )
    log.info("scheduled run %s: %s", "started" if started else "skipped", message)


scheduler = BackgroundScheduler(timezone=SCHEDULE_TZ)
scheduler.add_job(
    _scheduled_run,
    CronTrigger(hour=13, minute=0, timezone=SCHEDULE_TZ),
    id="daily",
    replace_existing=True,
    coalesce=True,
    max_instances=1,
    misfire_grace_time=3600,
)


def scheduler_status() -> dict[str, Any]:
    enabled = _load_schedule()["enabled"]
    job = scheduler.get_job("daily")
    next_run = None
    if job and enabled and job.next_run_time:
        next_run = job.next_run_time.isoformat()
    return {
        "enabled": enabled,
        "time": SCHEDULE_TIME,
        "timezone": SCHEDULE_TZ,
        "next_run": next_run,
    }


def apply_schedule(enabled: bool) -> dict[str, Any]:
    _save_schedule(enabled)
    job = scheduler.get_job("daily")
    if job is None:
        scheduler.add_job(
            _scheduled_run,
            CronTrigger(hour=13, minute=0, timezone=SCHEDULE_TZ),
            id="daily",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
    elif enabled:
        job.resume()
    else:
        job.pause()
    hub.publish({"type": "schedule", "message": f"Daily schedule {'enabled' if enabled else 'paused'}", **scheduler_status()})
    return scheduler_status()


# --------------------------------------------------------------------------- #
# Parsing the generated markdown and JSON
# --------------------------------------------------------------------------- #
SCRIPT_HEADING = re.compile(r"(?m)^#\s*Script\s+(\d+)\s*[-–—]\s*(.+?)\s*$")
# Beats appear as `**[HOOK - 70%]**`, `**[HOOK 70%]**` under a list item, or
# as plain bold `**HOOK (70%)**` / `**Beat 1 (70 -> 80%)**`.
BEAT_LINE = re.compile(
    r"(?m)^\s*(?:[-*]\s+)?\*\*(?:\[([^\]]+)\]|"
    r"((?:HOOK|BEAT|PEAK|DIP|LANDING|CTA|PAYOFF)\b[^*]*))\*\*\s*$",
    re.IGNORECASE,
)
LIST_MARKER = re.compile(r"^[-*•]\s+")
SPOKEN_PREFIX = re.compile(r"^(?:spoken|voice\s?over|vo|narration)\s*:\s*", re.IGNORECASE)
VISUAL_PREFIX = re.compile(r"^(?:visual|b-?roll|on[- ]screen|overlay|text)\s*:\s*", re.IGNORECASE)
# "70->80%" and "60-80%" are ranges; "Peak 1 - 90%" is a label separator.
# The percent may sit inside brackets or parentheses: "HOOK (70%)".
RANGE_ARROW = re.compile(r"(\d+)\s*(?:->|→)\s*(\d+)\s*%")
RANGE_TIGHT = re.compile(r"(\d+)[-–—](\d+)\s*%")
SINGLE_ENERGY = re.compile(r"(\d+)\s*%\s*[)\]]?\s*$")
STORY_HEADING = re.compile(r"(?m)^###\s+\d+\.\s+(.+?)\s*$")
CATEGORY_HEADING = re.compile(r"(?m)^##\s+(.+?)\s*$")
STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "its", "his", "her", "their", "are", "was", "were", "has", "have", "had",
    "not", "but", "you", "your", "about", "what", "why", "how", "just",
}


def _words(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {token for token in tokens if len(token) > 2 and token not in STOPWORDS}


def _overlap(left: str, right: str) -> float:
    a, b = _words(left), _words(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _field(body: str, label: str) -> str:
    """Read a `Label: value` line whatever the markdown emphasis is.

    The generator mixes `**Label:** v`, `*Label:* v` and `- **Label:** v`, so
    the line is stripped of asterisks and list markers before matching.
    """
    wanted = label.lower().rstrip(":").strip()
    for line in body.splitlines():
        plain = line.replace("**", "").replace("*", "").strip()
        if plain.startswith("- ") or plain.startswith("• "):
            plain = plain[2:].strip()
        lowered = plain.lower()
        if lowered.startswith(wanted + ":"):
            return " ".join(plain[len(wanted) + 1 :].split())
    return ""


def parse_brief(text: str) -> list[dict[str, Any]]:
    """Stories from data/context/DATE.md, with their category from the ## group."""
    if not text.strip():
        return []
    stories: list[dict[str, Any]] = []
    for match in STORY_HEADING.finditer(text):
        start = match.start()
        previous_categories = list(CATEGORY_HEADING.finditer(text, 0, start))
        category = previous_categories[-1].group(1).strip() if previous_categories else ""
        end = STORY_HEADING.search(text, match.end())
        body = text[match.end() : end.start() if end else len(text)]

        try:
            score = int(re.search(r"\*\*Viral Potential:\*\*\s*(\d+)", body).group(1))
        except (AttributeError, ValueError):
            score = None

        drivers_raw = _field(body, "View Drivers")
        drivers = [part.strip() for part in drivers_raw.split(",") if part.strip()]

        facts_block = re.search(r"\*\*Facts\*\*\s*\n(.*?)(?=\n\*\*|$)", body, re.S)
        facts = []
        if facts_block:
            facts = [
                line[2:].strip()
                for line in facts_block.group(1).splitlines()
                if line.strip().startswith("- ")
            ]
        if not facts:
            facts = re.findall(r"(?m)^-\s+(.+)$", body)[:4]

        why_match = re.search(r"\*\*Why it matters\*\*\s*\n+(.*?)(?=\n\*\*|\Z)", body, re.S)
        why = " ".join(why_match.group(1).split()) if why_match else ""

        sources = re.findall(r"https?://[^\s<>)\]]+", body)

        stories.append(
            {
                "headline": match.group(1).strip(),
                "category": category,
                "viral_score": score,
                "view_drivers": drivers,
                "viral_angle": _field(body, "Viral Angle / Hook"),
                "spike_reason": _field(body, "Spike Reason"),
                "comment_bait": _field(body, "Comment-Bait Angle"),
                "visual_hook": _field(body, "Visual Hook Suggestion"),
                "facts": facts,
                "why_it_matters": why,
                "sources": sources[:6],
            }
        )
    return stories


def _parse_beat_block(label_raw: str, content: str) -> dict[str, Any]:
    raw = " ".join(label_raw.split())
    energy = None
    energy_label = ""
    range_match = RANGE_ARROW.search(raw) or RANGE_TIGHT.search(raw)
    if range_match:
        low, high = int(range_match.group(1)), int(range_match.group(2))
        energy = max(low, high)
        energy_label = f"{low}–{high}%"
        raw = raw[: range_match.start()]
    else:
        single_match = SINGLE_ENERGY.search(raw)
        if single_match:
            low = int(single_match.group(1))
            energy = low
            energy_label = f"{low}%"
            raw = raw[: single_match.start()]
    name = raw.strip(" -–—:·([{")

    lines = content.splitlines()
    visual_lines = []
    spoken_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        stripped = LIST_MARKER.sub("", stripped).strip()
        bracket = re.match(r"^\*?\[(.+)\]\*?$", stripped)
        if bracket:
            visual_lines.append(VISUAL_PREFIX.sub("", bracket.group(1).strip()))
        else:
            spoken_lines.append(SPOKEN_PREFIX.sub("", stripped))
    spoken = " ".join(" ".join(spoken_lines).split())
    spoken = re.sub(r"\*?\[[^\]]*\]\*?", "", spoken).strip()
    return {
        "label": name,
        "energy": energy,
        "energy_label": energy_label,
        "spoken": spoken,
        "visual": " ".join(visual_lines),
    }


def _alternate_hooks(extras: str) -> list[str]:
    """Collect alt hooks from either `Alternate hook 1:` lines or `1. a / 2. b`."""
    hooks: list[str] = []
    for line in extras.splitlines():
        plain = line.replace("**", "").replace("*", "").strip()
        if plain.startswith("- ") or plain.startswith("• "):
            plain = plain[2:].strip()
        if not plain.lower().startswith("alternate hook"):
            continue
        if ":" not in plain:
            continue
        value = plain.split(":", 1)[1].strip()
        for part in re.split(r"\s+/\s+|\s+\|\s+", value):
            cleaned = re.sub(r"^\d+[.)]\s*", "", part).strip().strip('"“”')
            # Newer output puts the visual cue before the spoken hook.
            cleaned = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", cleaned).strip()
            cleaned = re.sub(r"^(?:spoken|voiceover)\s*:\s*", "", cleaned, flags=re.I).strip()
            if cleaned and cleaned not in hooks:
                hooks.append(cleaned)
    return hooks


def _script_scores(body: str) -> dict[str, Any]:
    scores: dict[str, Any] = {}
    plain = body.replace("**", "").replace("*", "")
    match = re.search(r"Scores:\s*(.+)", plain)
    segment = match.group(1) if match else plain
    for key, value in re.findall(r"([A-Z][A-Za-z]+)\s*:\s*(\d+(?:\.\d+)?)\s*/\s*10", segment):
        scores[key.lower()] = float(value)
    return scores


def parse_scripts(text: str, brief: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches = list(SCRIPT_HEADING.finditer(text))
    scripts: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        title = match.group(2).strip()

        script_block = body
        script_match = re.search(r"\*\*Script:\*\*\s*(.*?)(?=\n\*\*Viewer [Aa]nalysis|\Z)", body, re.S)
        if script_match:
            script_block = script_match.group(1)

        beats = []
        beat_matches = list(BEAT_LINE.finditer(script_block))
        for beat_index, beat in enumerate(beat_matches):
            beat_end = beat_matches[beat_index + 1].start() if beat_index + 1 < len(beat_matches) else len(script_block)
            label = (beat.group(1) or beat.group(2) or "").strip()
            beats.append(_parse_beat_block(label, script_block[beat.end() : beat_end]))

        extras = body[body.find("Extras:") :] if "Extras:" in body else ""
        alternates = _alternate_hooks(extras)
        caption = _field(extras, "Caption")
        thumbnail = _field(extras, "Thumbnail text")

        category, viral_score = "", None
        best_overlap = 0.0
        for story in brief:
            overlap = _overlap(title, story["headline"])
            if overlap > best_overlap:
                best_overlap = overlap
                category = story["category"]
                viral_score = story["viral_score"]

        scripts.append(
            {
                "num": int(match.group(1)),
                "title": title,
                "category": category if best_overlap >= 0.34 else "",
                "viral_score": viral_score if best_overlap >= 0.34 else None,
                "scores": _script_scores(body),
                "topic": _field(body, "Topic"),
                "why_it_matters": _field(body, "Why it matters"),
                "research": [
                    line[2:].strip()
                    for line in body.splitlines()
                    if line.strip().startswith("- ") and body.find("**Research points:**") < body.find(line) < body.find("**Script:**")
                ],
                "beats": beats,
                "alternate_hooks": alternates,
                "caption": caption,
                "thumbnail_text": thumbnail,
                "markdown": f"# Script {match.group(1)} - {title}\n\n{body}".strip(),
            }
        )
    return scripts


def parse_raw(date_str: str) -> dict[str, Any]:
    path = RAW_DIR / f"{date_str}.json"
    if not path.exists():
        return {"summary": {}, "items": [], "counts": {"total": 0, "fresh": 0}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.warning("raw file is corrupt: %s", path)
        return {"summary": {}, "items": [], "counts": {"total": 0, "fresh": 0}}

    all_items = data.get("items") or []
    fresh = [item for item in all_items if not item.get("stale")]
    fresh.sort(key=lambda item: float(item.get("velocity_score") or 0), reverse=True)
    items = [
        {
            "id": item.get("id"),
            "title": item.get("title"),
            "url": item.get("url"),
            "source": item.get("source"),
            "channel": item.get("channel"),
            "category": item.get("category"),
            "velocity_score": item.get("velocity_score"),
            "engagement": item.get("meta") or {},
            "published_at": item.get("published_at"),
            "author": item.get("author"),
            "text": " ".join((item.get("text") or "").split())[:400],
            "also_seen_in": item.get("also_seen_in") or [],
        }
        for item in fresh
    ]
    return {
        "summary": data.get("summary") or {},
        "failures": data.get("failures") or [],
        "items": items,
        "counts": {"total": len(all_items), "fresh": len(fresh)},
    }


def available_dates() -> list[dict[str, Any]]:
    dates: set[str] = set()
    for folder, suffix in ((OUTPUT_DIR, ".md"), (CONTEXT_DIR, ".md"), (RAW_DIR, ".json")):
        if not folder.exists():
            continue
        for path in folder.glob(f"*{suffix}"):
            if DATE_RE.match(path.stem):
                dates.add(path.stem)
    rows = []
    for date_str in sorted(dates, reverse=True):
        rows.append(
            {
                "date": date_str,
                "scripts": (OUTPUT_DIR / f"{date_str}.md").exists(),
                "brief": (CONTEXT_DIR / f"{date_str}.md").exists(),
                "raw": (RAW_DIR / f"{date_str}.json").exists(),
            }
        )
    return rows


def load_run(date_str: str) -> dict[str, Any]:
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    brief_text = ""
    brief_path = CONTEXT_DIR / f"{date_str}.md"
    if brief_path.exists():
        brief_text = brief_path.read_text(encoding="utf-8")
    brief = parse_brief(brief_text)

    output_text = ""
    output_path = OUTPUT_DIR / f"{date_str}.md"
    if output_path.exists():
        output_text = output_path.read_text(encoding="utf-8")
    scripts = parse_scripts(output_text, brief)

    raw = parse_raw(date_str)
    return {
        "date": date_str,
        "scripts": scripts,
        "brief": brief,
        "raw": raw["items"],
        "counts": {
            "scripts": len(scripts),
            "brief": len(brief),
            "raw": raw["counts"]["fresh"],
            "raw_total": raw["counts"]["total"],
        },
        "sources": raw["summary"],
    }


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    hub.loop = asyncio.get_running_loop()
    for folder in (RAW_DIR, CONTEXT_DIR, OUTPUT_DIR, LOG_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    if not HISTORY_PATH.exists():
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text("[]", encoding="utf-8")
    scheduler.start()
    if not _load_schedule()["enabled"]:
        job = scheduler.get_job("daily")
        if job:
            job.pause()
    log.info("data dir %s | schedule %s", DATA_DIR, scheduler_status())
    poll_task = await _start_telegram()
    yield
    if poll_task is not None:
        poll_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await poll_task
    for task in list(_background_tasks):
        task.cancel()
    scheduler.shutdown(wait=False)


app = FastAPI(title="Tech News & Reel Script Agent", lifespan=lifespan)


class RunRequest(BaseModel):
    force: bool = False
    skip_collect: bool = False
    send_telegram: bool = True


class ScheduleRequest(BaseModel):
    enabled: bool


def require_pin(header_pin: str | None) -> None:
    expected = setting("APP_RUN_PIN")
    if not expected:
        return
    if not header_pin or not secrets.compare_digest(header_pin, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing PIN")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    current = snapshot()
    current["pin_required"] = bool(setting("APP_RUN_PIN"))
    current["schedule"] = scheduler_status()
    current["data_dir"] = str(DATA_DIR)
    current["llm_configured"] = bool(setting("LLM_API_KEY"))
    current["telegram"] = {
        "enabled": bool(setting("TELEGRAM_BOT_TOKEN")),
        "mode": telegram_mode,
        "dashboard_url": PUBLIC_DASHBOARD_URL or None,
        "allowed_chats": len(telegram_bot.allowed_chat_ids()),
    }
    return current


@app.get("/api/runs")
def api_runs() -> dict[str, Any]:
    return {"dates": available_dates()}


@app.get("/api/runs/{date_str}")
def api_run(date_str: str) -> dict[str, Any]:
    return load_run(date_str)


@app.get("/api/stream")
async def api_stream(request: Request) -> StreamingResponse:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2000)
    hub.clients.add(queue)

    async def events():
        try:
            yield "retry: 3000\n\n"
            yield f"event: snapshot\ndata: {json.dumps({'state': snapshot(), 'schedule': scheduler_status()})}\n\n"
            for event in list(hub.history)[-120:]:
                yield f"data: {json.dumps(event)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            hub.clients.discard(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/api/run")
def api_run_start(payload: RunRequest, x_run_pin: str | None = Header(default=None)) -> JSONResponse:
    require_pin(x_run_pin)
    options = {
        "force": payload.force,
        "skip_collect": payload.skip_collect,
        "send_telegram": payload.send_telegram,
    }
    started, message = start_run(options, trigger="manual")
    return JSONResponse(status_code=202 if started else 200, content={"started": started, "message": message})


@app.post("/api/schedule")
def api_schedule(payload: ScheduleRequest, x_run_pin: str | None = Header(default=None)) -> dict[str, Any]:
    require_pin(x_run_pin)
    return apply_schedule(payload.enabled)


@app.post("/api/telegram/webhook")
async def api_telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
) -> dict[str, bool]:
    """Telegram's webhook: check the secret, answer at once, run in background."""
    expected = telegram_bot.webhook_secret() if setting("TELEGRAM_BOT_TOKEN") else ""
    if expected and (
        not x_telegram_bot_api_secret_token
        or not secrets.compare_digest(x_telegram_bot_api_secret_token, expected)
    ):
        raise HTTPException(status_code=403, detail="Invalid Telegram secret token")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    _spawn(handle_telegram_update(payload))
    return {"ok": True}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


def main(argv: list[str] | None = None) -> int:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Serve the Tech News web app.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8000))
    args = parser.parse_args(argv)
    uvicorn.run("app.server:app", host=args.host, port=args.port, workers=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
