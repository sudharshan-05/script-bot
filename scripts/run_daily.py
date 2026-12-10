#!/usr/bin/env python3
"""Phase 4 daily runner: doctor -> collect -> triage -> write, then deliver.

Run by hand or from Task Scheduler (daily 1:00 PM plus at logon; the guard
below makes sure only the first trigger each day does the work):

    python scripts/run_daily.py

Every step is logged to logs/daily.log (UTF-8). A step that fails stops the
chain and returns a non-zero exit code, so Task Scheduler can flag the run.

Telegram delivery is mobile-first: a short header with the date and the top
three stories, then one message per Reel script, split on paragraph (then
sentence) boundaries so nothing is cut mid-sentence.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from triage import load_env

ROOT = Path(__file__).resolve().parent.parent
# Agent Reach lives in its own uv tool environment; the project interpreter
# cannot import it, so the doctor step must run under that interpreter.
AR_PYTHON = os.environ.get("AR_PYTHON") or os.path.expandvars(
    r"%APPDATA%\uv\tools\agent-reach\Scripts\python.exe"
)
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser()
RAW_DIR = DATA_DIR / "data" / "raw"
CONTEXT_DIR = DATA_DIR / "data" / "context"
OUTPUT_DIR = DATA_DIR / "outputs"
LOG_DIR = DATA_DIR / "logs"
LOG_PATH = LOG_DIR / "daily.log"

# Telegram rejects anything over 4096 characters; leave room for HTML tags.
TELEGRAM_LIMIT = 3900
DISCORD_LIMIT = 1900
MAX_CHUNKS = 4

log = logging.getLogger("daily")


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def run_step(
    name: str,
    argv: list[str],
    required: bool = True,
    dry_run: bool = False,
    python: str | None = None,
) -> bool:
    """Run one pipeline step as a child process and mirror its output to the log."""
    interpreter = python or sys.executable
    if dry_run:
        log.info("[dry-run] would run: %s", " ".join([interpreter, *argv]))
        return True

    log.info("=== %s ===", name)
    started = time.monotonic()
    try:
        proc = _run(argv, interpreter)
    except OSError as exc:
        log.error("%s could not start: %s", name, exc)
        return not required

    for line in (proc.stdout or "").splitlines():
        if line.strip():
            log.info("  %s", line)
    for line in (proc.stderr or "").splitlines():
        if line.strip():
            log.warning("  %s", line)

    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        log.error("%s failed (exit %d) after %.1fs", name, proc.returncode, elapsed)
        return not required
    log.info("%s ok in %.1fs", name, elapsed)
    return True


def _run(argv: list[str], interpreter: str):
    import subprocess

    return subprocess.run(
        [interpreter, *argv],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# --------------------------------------------------------------------------- #
# Message building
# --------------------------------------------------------------------------- #
SCRIPT_HEADING = re.compile(r"(?m)^#\s*Script\s+(\d+)\s*[-–—]\s*(.+?)\s*$")
STORY_HEADING = re.compile(r"(?m)^###\s*\d+\.\s*(.+?)\s*$")
SCORE_LINE = re.compile(r"\*\*Viral Potential:\*\*\s*(\d+)\s*/\s*10")


def _brief_topics(date_str: str, limit: int = 3) -> list[tuple[str, int | None]]:
    """Top stories and viral scores, read from the day's brief."""
    path = CONTEXT_DIR / f"{date_str}.md"
    if not path.exists():
        return []
    topics: list[tuple[str, int | None]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        heading = STORY_HEADING.match(line)
        if heading:
            topics.append((heading.group(1).strip(), None))
            continue
        score = SCORE_LINE.search(line)
        if score and topics and topics[-1][1] is None:
            topics[-1] = (topics[-1][0], int(score.group(1)))
    # The brief is grouped by category; the header wants the highest scores.
    topics.sort(key=lambda topic: (topic[1] is None, -(topic[1] or 0)))
    return topics[:limit]


STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "its", "his", "her", "their", "are", "was", "were", "has", "have", "had",
    "its", "not", "but", "you", "your", "about", "what", "why", "how",
}


def _words(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return {token for token in tokens if len(token) > 2 and token not in STOPWORDS}


def _title_overlap(left: str, right: str) -> float:
    """Shared-word share of the shorter title; 0.0 when nothing matches."""
    a, b = _words(left), _words(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _script_topics(
    date_str: str, titles: list[str], limit: int = 3
) -> list[tuple[str, int | None]]:
    """Header topics are the scripts actually sent, not the brief's raw order.

    A viral score is attached only when a brief headline clearly matches the
    script title; no score is better than the wrong score.
    """
    brief = _brief_topics(date_str, limit=50)
    topics: list[tuple[str, int | None]] = []
    for title in titles[:limit]:
        best_score: int | None = None
        best_overlap = 0.0
        for headline, score in brief:
            overlap = _title_overlap(title, headline)
            if overlap > best_overlap:
                best_overlap, best_score = overlap, score
        topics.append((title, best_score if best_overlap >= 0.5 else None))
    return topics


def split_scripts(text: str) -> tuple[str, list[tuple[str, str]]]:
    """(preamble, [(title, body)]) from the generated Reel file."""
    text = text.replace("\r\n", "\n")
    matches = list(SCRIPT_HEADING.finditer(text))
    if not matches:
        return "", []
    scripts: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        body = re.sub(r"\n---\s*$", "", body).strip()
        scripts.append((match.group(2).strip(), body))
    return text[: matches[0].start()].strip(), scripts


def build_header(date_str: str, topics: list[tuple[str, int | None]], script_count: int) -> str:
    lines = [f"🗓 Tech News — {date_str}", ""]
    if topics:
        lines.append("Top 3 hot topics:")
        for index, (headline, score) in enumerate(topics, 1):
            suffix = f" — {score}/10" if score is not None else ""
            lines.append(f"{index}. {headline}{suffix}")
        lines.append("")
    lines.append(f"{script_count} Reel script{'s' if script_count != 1 else ''} below.")
    return "\n".join(lines)


def md_to_telegram_html(text: str) -> str:
    """Escape first, then apply the only tags Telegram's HTML mode accepts."""
    text = html.escape(text.replace("\r\n", "\n"), quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?m)^#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "• ", text)
    text = text.replace("`", "")
    # A stray tag-like sequence from the model must never reach the API.
    text = re.sub(r"</?(?!b>|/b)[a-zA-Z][^>]*>", "", text)
    return text.strip()


def _plain(chunk: str) -> str:
    return re.sub(r"</?b>", "", chunk).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _split_at_sentence(text: str, limit: int) -> str:
    """Largest prefix ending at a sentence or word boundary within the limit."""
    window = text[:limit]
    best = max(window.rfind(". "), window.rfind("? "), window.rfind("! "), window.rfind(".\n"))
    if best > limit // 3:
        return window[: best + 1]
    space = window.rfind(" ")
    return window[:space] if space > limit // 3 else window


def chunk_text(text: str, limit: int) -> list[str]:
    """Paragraph-first chunking; oversized paragraphs break between sentences."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    current = ""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(paragraph) > limit:
            head = _split_at_sentence(paragraph, limit)
            chunks.append(head.strip())
            paragraph = paragraph[len(head) :].strip()
        current = paragraph
    if current:
        chunks.append(current)
    return chunks


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #
def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {}


def _retry_after(body: str) -> int:
    try:
        return int(json.loads(body).get("parameters", {}).get("retry_after", 3))
    except (json.JSONDecodeError, TypeError, ValueError):
        return 3


def send_telegram(token: str, chat_id: str, text: str) -> int:
    """Send one message as Telegram HTML, falling back to plain text on 400."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": md_to_telegram_html(text),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for attempt in (1, 2):
        try:
            result = _post_json(url, payload)
            return int((result.get("result") or {}).get("message_id") or 0)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 400:
                # Formatting rejected: resend the same text without parse_mode.
                log.warning("telegram rejected formatting (%s); resending plain", body[:120])
                plain = dict(payload, text=_plain(payload["text"]))
                plain.pop("parse_mode", None)
                result = _post_json(url, plain)
                return int((result.get("result") or {}).get("message_id") or 0)
            if exc.code == 429 and attempt == 1:
                wait = _retry_after(body)
                log.warning("telegram rate limit; retrying in %ds", wait)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError("telegram send failed after retry")


def _build_messages(date_str: str) -> list[str]:
    """Header + one message per script, in the order Telegram should show them."""
    output_path = OUTPUT_DIR / f"{date_str}.md"
    if not output_path.exists():
        return []
    _, scripts = split_scripts(output_path.read_text(encoding="utf-8"))
    # Always mirror the scripts below: raw brief order and script order differ.
    topics = _script_topics(date_str, [title for title, _ in scripts])
    messages: list[str] = []
    if scripts:
        messages.append(build_header(date_str, topics, len(scripts)))
    for index, (title, body) in enumerate(scripts, 1):
        messages.append(f"# Script {index} — {title}\n\n{body}")
    return messages


def deliver(date_str: str, config: dict[str, str], dry_run: bool = False) -> None:
    """Best-effort Telegram/Discord delivery; never fails the run."""
    messages = _build_messages(date_str)
    if not messages:
        log.warning("nothing to deliver: %s is missing or has no scripts", OUTPUT_DIR / f"{date_str}.md")
        return

    token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")
    webhook = config.get("DISCORD_WEBHOOK_URL")
    if not (token and chat_id) and not webhook:
        log.info("delivery skipped: set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID or DISCORD_WEBHOOK_URL")
        return

    if dry_run:
        targets = [name for name, ok in (("telegram", token and chat_id), ("discord", webhook)) if ok]
        plan = sum(len(chunk_text(message, TELEGRAM_LIMIT)) for message in messages)
        log.info("[dry-run] would deliver %d messages (~%d parts) to %s", len(messages), plan, " + ".join(targets))
        return

    if token and chat_id:
        sent = 0
        try:
            for message in messages:
                for chunk in chunk_text(message, TELEGRAM_LIMIT)[:MAX_CHUNKS]:
                    message_id = send_telegram(token, chat_id, chunk)
                    sent += 1
                    log.info("telegram: part %d sent (message %s)", sent, message_id or "?")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:160] if exc.fp else ""
            log.warning("telegram delivery failed after %d part(s): HTTP %s %s", sent, exc.code, detail)
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
            log.warning("telegram delivery failed after %d part(s): %s", sent, exc)

    if webhook:
        text = "\n\n".join(messages)
        for index, chunk in enumerate(chunk_text(text, DISCORD_LIMIT), 1):
            try:
                _post_json(webhook, {"content": chunk, "allowed_mentions": {"parse": []}})
                log.info("discord: part %d sent", index)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                log.warning("discord delivery failed (part %d): %s", index, exc)
                break


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def setup_logging(quiet: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers,
        force=True,
    )


def load_config() -> dict[str, str]:
    """`.env` values, with real environment variables winning (for test runs)."""
    config = load_env()
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL"):
        if os.environ.get(key):
            config[key] = os.environ[key]
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the full daily tech-news pipeline.")
    parser.add_argument("--date", default=None, help="date to process (default: today, UTC)")
    parser.add_argument("--dry-run", action="store_true", help="show the plan; no network, model calls or writes")
    parser.add_argument("--skip-collect", action="store_true", help="reuse today's data/raw file")
    parser.add_argument("--deliver-only", action="store_true", help="skip the pipeline and deliver existing output")
    parser.add_argument("--no-deliver", action="store_true", help="skip Telegram/Discord delivery")
    parser.add_argument("--force", action="store_true", help="re-run even if today's output already exists")
    parser.add_argument("--quiet", action="store_true", help="log to file only")
    args = parser.parse_args(argv)

    setup_logging(args.quiet)
    date_str = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    date_args = ["--date", date_str] if args.date else []

    log.info("daily run %s start (pid %d, %s)", date_str, os.getpid(), "dry-run" if args.dry_run else "live")

    # Once-per-day guard: logon and daily triggers can both fire; only the
    # first one that finds no output for today does the work.
    output_path = OUTPUT_DIR / f"{date_str}.md"
    if not (args.dry_run or args.deliver_only or args.force):
        if output_path.exists() and output_path.stat().st_size > 0:
            log.info(
                "Already generated today's output (outputs/%s). Skipping. Pass --force to re-run.",
                output_path.name,
            )
            return 0

    if args.deliver_only:
        deliver(date_str, load_config(), dry_run=args.dry_run)
        log.info("daily run %s complete (deliver only)", date_str)
        return 0

    # Doctor is advisory: a stale browser session must not block the whole run.
    ar_python = AR_PYTHON if Path(AR_PYTHON).exists() else sys.executable
    if not run_step(
        "doctor", ["scripts/ar.py", "doctor", "--text"], required=False, dry_run=args.dry_run, python=ar_python
    ):
        log.warning("browser/channel check reported problems; continuing")

    if args.skip_collect:
        raw_path = RAW_DIR / f"{date_str}.json"
        if not raw_path.exists():
            log.error("--skip-collect but %s is missing", raw_path)
            return 2
        log.info("skipping collect; reusing %s", raw_path.name)
    elif not run_step("collect", ["scripts/collect.py"], dry_run=args.dry_run):
        log.error("collection failed; stopping")
        return 1

    if not run_step("triage", ["scripts/triage.py", *date_args], dry_run=args.dry_run):
        log.error("triage failed; stopping")
        return 1

    if not run_step("write", ["scripts/write.py", *date_args], dry_run=args.dry_run):
        log.error("writer failed; stopping")
        return 1

    if args.no_deliver:
        log.info("delivery disabled by --no-deliver")
    else:
        deliver(date_str, load_config(), dry_run=args.dry_run)

    log.info("daily run %s complete", date_str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
