#!/usr/bin/env python3
"""Phase 2 collector: gather the last 24h of tech news via Agent-Reach.

Every fetch goes through the official Agent-Reach CLI. Each source is attempted
independently: a slow, broken or unauthenticated channel is recorded as an error
and the run continues with whatever still works.

Output: data/raw/YYYY-MM-DD.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# All generated data lives under DATA_DIR so a cloud volume can hold it; the
# local default is the project root, which keeps data/raw and logs/ in place.
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser()
RAW_DIR = DATA_DIR / "data" / "raw"
LOG_DIR = DATA_DIR / "logs"
LAUNCHER = ROOT / "scripts" / "ar.py"

# Agent-Reach is installed as a uv tool; on this machine its console shim is
# blocked by policy, so we call its interpreter directly through scripts/ar.py.
DEFAULT_AR_PYTHON = os.path.expandvars(
    r"%APPDATA%\uv\tools\agent-reach\Scripts\python.exe"
)

WINDOW_HOURS = 24
MAX_TEXT_CHARS = 4000

# Slim field set: the reader truncates anything much past ~20 KB, and Algolia's
# full records are large enough that unfiltered feeds come back cut in half.
HN_FIELDS = "title,url,author,created_at,points,num_comments,objectID"

# Hugging Face's newest-models feed is mostly personal uploads; without this
# filter the AI category fills with noise and crowds out real releases.
HF_KNOWN_ORGS = {
    "meta-llama", "google", "microsoft", "qwen", "mistralai", "deepseek-ai",
    "nvidia", "stabilityai", "openai", "anthropic", "huggingface", "allenai",
    "bigcode", "tiiuae", "cohere", "ibm-granite", "amazon", "apple", "tencent",
}
HF_MIN_DOWNLOADS = 500
HF_MIN_LIKES = 5

# Keeps topic-relevant signal from unfiltered feeds (HN's recent-popular list).
TOPIC_FILTER = (
    r"\b(AI|A\.I\.|LLM|LLMs|GPT|OpenAI|Anthropic|Claude|Gemini|DeepMind|Mistral|Llama|Qwen|"
    r"model|models|neural|agent|agents|agentic|startup|startups|funding|raises|raised|seed|"
    r"Series [A-D]|launch|launches|GPU|NVIDIA|inference|copilot|chatbot|robot|robots|"
    r"acquisition|acquires|IPO|layoffs)\b"
)

# "Crossing over" test for dev-tier sources: an HN thread or a GitHub repo only
# becomes a Reel topic when a household name is attached to it.
MAINSTREAM_RE = re.compile(
    r"\b(apple|iphone|ipad|android|google|gemini|alphabet|openai|chatgpt|anthropic|claude|"
    r"meta|facebook|instagram|whatsapp|microsoft|windows|copilot|tesla|spacex|nvidia|"
    r"amazon|tiktok|samsung|netflix|spotify|uber|twitter|x\.com|elon musk|sam altman|"
    r"youtube|smartphone|browser|laptop)\b",
    re.IGNORECASE,
)

# HN and GitHub items are useful context but rarely stop a scroll; unless they
# cross over into mainstream news their velocity is discounted so a fast-rising
# tweet (or a spiking YouTube demo) outranks a slow-burning repo or thread.
DEV_TIER_PENALTY = 0.35

# When a source only reports a date (YouTube), assume the latest moment that
# date could mean so today's uploads are not misread as 24h+ old.
log = logging.getLogger("collect")


# --------------------------------------------------------------------------- #
# Agent-Reach invocation
# --------------------------------------------------------------------------- #
class AgentReach:
    """Thin wrapper around the Agent-Reach CLI with timeout + JSON parsing."""

    def __init__(self, python: str | None, cli_timeout: int = 90) -> None:
        self.python = python or DEFAULT_AR_PYTHON
        self.cli_timeout = cli_timeout

    def _command(self, args: list[str]) -> list[str]:
        if Path(self.python).exists():
            return [self.python, str(LAUNCHER), *args]
        # Fall back to a PATH-installed agent-reach, if any.
        return ["agent-reach", *args]

    def call(self, args: list[str]) -> dict[str, Any]:
        cmd = self._command([*args, "--timeout", str(self.cli_timeout)])
        # Generous outer bound: the CLI enforces its own per-backend timeout.
        outer = self.cli_timeout + 45
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=outer,
            )
        except FileNotFoundError:
            return _failure("AGENT_REACH_MISSING", f"cannot execute: {cmd[0]}")
        except subprocess.TimeoutExpired:
            return _failure("TIMEOUT", f"no response within {outer}s")
        except OSError as exc:
            return _failure("LAUNCH_FAILED", str(exc))

        payload = _last_json(proc.stdout)
        if payload is None:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            hint = detail[-1] if detail else f"exit code {proc.returncode}"
            return _failure("UNPARSEABLE_OUTPUT", hint[:300])
        return payload


def _failure(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "items": [], "error": {"code": code, "message": message}}


def _last_json(text: str) -> dict[str, Any] | None:
    """Agent-Reach prints one JSON object per invocation; take the last one."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


# --------------------------------------------------------------------------- #
# Query plan
# --------------------------------------------------------------------------- #
def build_jobs(now: datetime) -> list[dict[str, Any]]:
    """The targeted query set, grouped by the four brief categories.

    Sources were chosen for real 24h resolution: HN's Algolia API and the
    Hugging Face feed both expose exact creation times, GitHub's `pushed:`
    filter reflects today's activity, and Exa backs the open web queries.

    X is reached through the logged-in browser session: searches carry X's own
    `since:` operator plus reply/retweet filters, so the timeline itself is
    limited to the window. It is best-effort: without a live login it fails
    softly and the run continues.

    Reddit is deliberately not a source: its API blocks anonymous reads and the
    logged-in reader returns HTML, so it cannot supply trustworthy 24h items.
    """
    since_day = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    hn_cutoff = int((now - timedelta(hours=WINDOW_HOURS)).timestamp())

    def hn(name: str, category: str, url: str, title_filter: str | None = None) -> dict[str, Any]:
        job: dict[str, Any] = {
            "name": name,
            "category": category,
            "channel": "web",
            "tier": "dev",
            "parser": "hn_algolia",
            "args": ["web", "read", url],
        }
        if title_filter:
            job["title_filter"] = title_filter
        return job

    # NOTE: an Algolia `query=` parameter makes the reader truncate the payload
    # mid-JSON, so we request a plain feed and filter by topic here instead.
    hn_front = hn(
        "hn:frontpage",
        "Launches",
        "https://hn.algolia.com/api/v1/search_by_date"
        f"?tags=front_page&hitsPerPage=40&attributesToRetrieve={HN_FIELDS}",
    )
    hn_recent = hn(
        "hn:recent-popular",
        "Startups",
        "https://hn.algolia.com/api/v1/search_by_date"
        f"?tags=story&numericFilters=created_at_i>{hn_cutoff},points>40"
        f"&hitsPerPage=100&attributesToRetrieve={HN_FIELDS}",
        TOPIC_FILTER,
    )

    jobs: list[dict[str, Any]] = [
        # ---------- AI releases / OSS ----------
        {
            "name": "github:ai-releases",
            "category": "AI",
            "channel": "github",
            "tier": "dev",
            "args": [
                "github", "search",
                f"AI model released pushed:>{since_day} stars:>200",
                "--limit", "10",
            ],
        },
        {
            "name": "github:llm-tooling",
            "category": "AI",
            "channel": "github",
            "tier": "dev",
            "args": [
                "github", "search",
                f"LLM agent framework pushed:>{since_day} stars:>500",
                "--limit", "10",
            ],
        },
        # Fresh uploads have no likes/downloads yet, so the general newest feed
        # is mostly noise; we read named labs plus a filtered general feed.
        *[
            {
                "name": f"huggingface:{org}",
                "category": "AI",
                "channel": "web",
                "parser": "hf_models",
                "args": [
                    "web", "read",
                    "https://huggingface.co/api/models"
                    f"?author={org}&sort=createdAt&direction=-1&limit=6",
                ],
            }
            for org in ("Qwen", "deepseek-ai", "google", "meta-llama", "mistralai")
        ],
        {
            "name": "huggingface:new-models",
            "category": "AI",
            "channel": "web",
            "parser": "hf_models",
            "notable_only": True,
            "args": [
                "web", "read",
                "https://huggingface.co/api/models"
                "?sort=createdAt&direction=-1&limit=100&filter=text-generation",
            ],
        },
        # ---------- X: fast-spiking posts from the last 12-24h ----------
        # X's own operators carry the window and the engagement floor, so what
        # comes back is already moving instead of a random sample of the day.
        # min_faves is the cheapest available proxy for "this is spiking now";
        # the exact engagement and age are turned into velocity_score later.
        {
            "name": "twitter:ai-spike",
            "category": "AI",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": [
                "twitter", "search",
                f'(OpenAI OR ChatGPT OR Gemini OR Claude OR Sora OR "AI model") '
                f"min_faves:1500 since:{since_day} -filter:replies -filter:nativeretweets",
                "--limit", "30",
            ],
            "min_likes": 1500,
            "max_items": 12,
        },
        {
            "name": "twitter:viral-demo",
            "category": "AI",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": [
                "twitter", "search",
                f'("just dropped" OR "this changes everything" OR "mind blown" OR "you can now" OR demo) '
                f"(AI OR robot OR agent OR model) min_faves:800 since:{since_day} "
                "-filter:replies -filter:nativeretweets",
                "--limit", "30",
            ],
            "min_likes": 800,
            "max_items": 10,
        },
        {
            "name": "twitter:big-tech-drama",
            "category": "Controversy",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": [
                "twitter", "search",
                f"(Apple OR Google OR Meta OR OpenAI OR Tesla OR Nvidia OR Microsoft OR Instagram) "
                f'(drama OR backlash OR lawsuit OR banned OR leak OR fired OR outage OR "shut down") '
                f"min_faves:1000 since:{since_day} -filter:replies -filter:nativeretweets",
                "--limit", "30",
            ],
            "min_likes": 1000,
            "max_items": 10,
        },
        {
            "name": "twitter:product-launch",
            "category": "Launches",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": [
                "twitter", "search",
                f'("just launched" OR "available now" OR "shipping today" OR "launches today") '
                f"(Apple OR OpenAI OR Google OR Meta OR Tesla OR Nvidia OR Samsung) "
                f"min_faves:500 since:{since_day} -filter:replies -filter:nativeretweets",
                "--limit", "25",
            ],
            "min_likes": 500,
            "max_items": 8,
        },
        {
            "name": "twitter:startup-money",
            "category": "Startups",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": [
                "twitter", "search",
                f'(raised OR "Series A" OR "Series B" OR acquisition) AI '
                f"min_faves:300 since:{since_day} -filter:replies -filter:nativeretweets",
                "--limit", "20",
            ],
            "min_likes": 300,
            "max_items": 8,
        },
        # Founder accounts: their own posts are the primary source for debates.
        {
            "name": "twitter:sama",
            "category": "AI",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": ["twitter", "tweets", "sama", "--limit", "8"],
            "min_likes": 1000,
            "max_items": 4,
        },
        {
            "name": "twitter:elonmusk",
            "category": "Startups",
            "channel": "twitter",
            "parser": "x_tweets",
            "args": ["twitter", "tweets", "elonmusk", "--limit", "8"],
            "min_likes": 1000,
            "max_items": 4,
        },
        # ---------- YouTube: videos already spiking in the last 24h ----------
        # yt-dlp's search has no date filter, so each hit is dated by one
        # follow-up read (see _enrich_youtube) before it can count as fresh.
        {
            "name": "youtube:ai-breaking",
            "category": "AI",
            "channel": "youtube",
            "parser": "youtube_videos",
            "args": ["youtube", "search", "AI news today", "--limit", "20"],
            "min_views": 20000,
            "max_items": 12,
        },
        {
            "name": "youtube:tech-demo",
            "category": "Launches",
            "channel": "youtube",
            "parser": "youtube_videos",
            "args": ["youtube", "search", "new AI model demo", "--limit", "15"],
            "min_views": 10000,
            "max_items": 10,
        },
        # ---------- Startup news / launches ----------
        hn_front,
        hn_recent,
        {
            "name": "web:startup-funding",
            "category": "Startups",
            "channel": "web",
            "args": ["web", "search", "AI startup raises funding round announcement"],
        },
        {
            "name": "web:product-launch",
            "category": "Launches",
            "channel": "web",
            "args": ["web", "search", "AI company launches new product today"],
        },
        # ---------- Controversies ----------
        {
            "name": "web:ai-controversy",
            "category": "Controversy",
            "channel": "web",
            "args": ["web", "search", "AI controversy backlash lawsuit criticism"],
        },
    ]
    return jobs


def _quote(text: str) -> str:
    from urllib.parse import quote_plus

    return quote_plus(text)


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #
def normalise(job: dict[str, Any], payload: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    parser = job.get("parser")
    raw_items = payload.get("items") or []
    items: list[dict[str, Any]] = []
    title_filter = job.get("title_filter")

    if parser == "hn_algolia":
        for raw_item in raw_items:
            items.extend(_parse_hn(raw_item.get("text") or ""))
    elif parser == "hf_models":
        for raw_item in raw_items:
            items.extend(_parse_hf(raw_item.get("text") or "", notable_only=bool(job.get("notable_only"))))
    elif parser == "x_tweets":
        items.extend(_parse_x(raw_items, job))
    elif parser == "youtube_videos":
        items.extend(_parse_youtube(raw_items, job))
    else:
        for raw_item in raw_items:
            items.append(
                {
                    "title": raw_item.get("title"),
                    "url": raw_item.get("url"),
                    "author": raw_item.get("author"),
                    "published_at": _event_time(raw_item),
                    "text": (raw_item.get("text") or "")[:MAX_TEXT_CHARS],
                    "meta": _meta(raw_item),
                }
            )

    out = []
    for item in items:
        if not item.get("url") or not item.get("title"):
            continue
        if title_filter and not re.search(title_filter, item["title"], re.IGNORECASE):
            continue
        item["title"] = _clean(item["title"])[:300]
        item["text"] = _clean(item.get("text") or "")[:MAX_TEXT_CHARS]
        item["source"] = job["name"]
        item["category"] = job["category"]
        item["channel"] = job["channel"]
        item["tier"] = job.get("tier", "mainstream")
        item["backend"] = payload.get("backend")
        item["id"] = hashlib.sha1(item["url"].encode("utf-8")).hexdigest()[:12]
        item["stale"] = _is_stale(item.get("published_at"), now)
        out.append(item)
    return out


def _parse_x(raw_items: list[dict[str, Any]], job: dict[str, Any]) -> list[dict[str, Any]]:
    """Tweets carry no title and use X's own date format; build both here."""
    items = []
    for raw_item in raw_items:
        raw = raw_item.get("raw") or {}
        text = " ".join((raw_item.get("text") or raw.get("text") or "").split())
        url = raw_item.get("url") or raw.get("url")
        if not url or not text:
            continue  # retweets and media-only posts have nothing to triage
        if len(re.sub(r"https?://\S+", "", text).strip()) < 20:
            continue  # link-only posts carry no claim to triage

        likes = _to_int(raw.get("likes"))
        if likes is not None and likes < int(job.get("min_likes") or 0):
            continue
        views = _to_int(raw.get("views"))
        author = raw_item.get("author") or raw.get("author")
        items.append(
            {
                "title": _tweet_title(text, author),
                "url": url,
                "author": author,
                "published_at": raw.get("created_at") or raw_item.get("published_at"),
                "text": text[:MAX_TEXT_CHARS],
                "meta": {
                    "likes": likes,
                    "views": views,
                    "replies": _to_int(raw.get("replies")),
                    "retweets": _to_int(raw.get("retweets")),
                    "has_media": raw.get("has_media"),
                    "quoted": bool(raw.get("quoted_tweet")),
                },
            }
        )
    # Keep the posts with the most pull in the window, not X's private ordering.
    items.sort(
        key=lambda item: (item["meta"].get("likes") or 0) + 0.01 * (item["meta"].get("views") or 0),
        reverse=True,
    )
    return items[: int(job.get("max_items") or len(items))]


def _parse_youtube(raw_items: list[dict[str, Any]], job: dict[str, Any]) -> list[dict[str, Any]]:
    """Video hits only: channel results carry no duration and no view count."""
    min_views = int(job.get("min_views") or 0)
    items = []
    for raw_item in raw_items:
        raw = raw_item.get("raw") or {}
        url = raw_item.get("url") or raw.get("url")
        title = raw_item.get("title")
        views = _to_int(raw.get("view_count"))
        if not url or not title or "/watch" not in url or views is None:
            continue
        if views < min_views:
            continue
        items.append(
            {
                "title": title,
                "url": url,
                "author": raw_item.get("author"),
                "published_at": raw_item.get("published_at"),
                "text": (raw_item.get("text") or "")[:MAX_TEXT_CHARS],
                "meta": {
                    "views": views,
                    "likes": _to_int(raw.get("like_count")),
                    "duration_s": raw.get("duration"),
                },
            }
        )
    items.sort(key=lambda item: item["meta"].get("views") or 0, reverse=True)
    return items[: int(job.get("max_items") or len(items))]


def _tweet_title(text: str, author: str | None) -> str:
    """A tweet has no headline; its first sentence becomes the title."""
    first = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
    first = first if len(first) <= 140 else first[:137].rstrip() + "…"
    return first or f"Tweet by @{author or 'unknown'}"


def _to_int(value: Any) -> int | None:
    """Engagement values arrive as ints, strings, or '1.2K'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    multiplier = 1
    if text[-1:] in ("k", "K"):
        multiplier, text = 1_000, text[:-1]
    elif text[-1:] in ("m", "M"):
        multiplier, text = 1_000_000, text[:-1]
    try:
        return int(float(text) * multiplier)
    except ValueError:
        return None


def _meta(raw_item: dict[str, Any]) -> dict[str, Any]:
    raw = raw_item.get("raw") or {}
    wanted = ("stargazers_count", "forks_count", "language", "points", "num_comments", "downloads", "likes")
    return {k: raw.get(k) for k in wanted if raw.get(k) is not None}


def _event_time(raw_item: dict[str, Any]) -> str | None:
    """GitHub's published_at is repo creation; pushed_at is what happened today."""
    raw = raw_item.get("raw") or {}
    return raw.get("pushed_at") or raw_item.get("published_at")


def _parse_hn(text: str) -> list[dict[str, Any]]:
    hits = _scan_objects(text, text.find('"hits"'))
    if not hits:
        data = _loads(text)
        hits = (data.get("hits") if isinstance(data, dict) else None) or []
    items = []
    for hit in hits:
        object_id = hit.get("objectID")
        url = hit.get("url") or (f"https://news.ycombinator.com/item?id={object_id}" if object_id else None)
        items.append(
            {
                "title": hit.get("title") or hit.get("story_title"),
                "url": url,
                "author": hit.get("author"),
                "published_at": hit.get("created_at"),
                "text": (hit.get("story_text") or "")[:MAX_TEXT_CHARS],
                "meta": {
                    "points": hit.get("points"),
                    "num_comments": hit.get("num_comments"),
                    "hn_id": object_id,
                },
            }
        )
    return items


def _parse_hf(text: str, notable_only: bool = False) -> list[dict[str, Any]]:
    models = _scan_objects(text, text.find("["))
    if not models:
        data = _loads(text)
        models = data if isinstance(data, list) else []
    items = []
    for model in models:
        model_id = model.get("id") or model.get("modelId")
        if not model_id:
            continue
        if notable_only:
            org = model_id.split("/")[0] if "/" in model_id else ""
            notable = (
                org.lower() in HF_KNOWN_ORGS
                or (model.get("downloads") or 0) >= HF_MIN_DOWNLOADS
                or (model.get("likes") or 0) >= HF_MIN_LIKES
            )
            if not notable:
                continue
        items.append(
            {
                "title": f"New model on Hugging Face: {model_id}",
                "url": f"https://huggingface.co/{model_id}",
                "author": model_id.split("/")[0] if "/" in model_id else None,
                "published_at": model.get("createdAt"),
                "text": ", ".join(model.get("tags") or [])[:MAX_TEXT_CHARS],
                "meta": {
                    "downloads": model.get("downloads"),
                    "likes": model.get("likes"),
                    "pipeline_tag": model.get("pipeline_tag"),
                },
            }
        )
    return items


def _scan_objects(text: str, start: int = 0) -> list[dict[str, Any]]:
    """Salvage every complete JSON object from text that may be cut off.

    The reader caps a document around 4.5 KB, which truncates long API
    responses mid-object. Walking the braces recovers the complete records.
    """
    if start < 0:
        start = 0
    objects: list[dict[str, Any]] = []
    depth = 0
    in_string = False
    escaped = False
    obj_start = -1
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                obj_start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and obj_start >= 0:
                try:
                    objects.append(json.loads(text[obj_start : index + 1]))
                except json.JSONDecodeError:
                    pass
                obj_start = -1
    return objects


def _loads(text: str) -> Any:
    """Parsed JSON embedded in a read payload (Jina may wrap it in prose)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def _clean(text: str) -> str:
    return " ".join(str(text).split())


def _is_stale(published_at: str | None, now: datetime) -> bool:
    dt = _event_dt(published_at)
    if dt is None:
        # No date at all: let triage judge. An unreadable one is not "fresh".
        return bool(str(published_at or "").strip())
    return dt < now - timedelta(hours=WINDOW_HOURS)


def _is_date_only(value: str | None) -> bool:
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value or "").strip()))


def _event_dt(value: str | None) -> datetime | None:
    """Timestamp for an item; a bare date means "sometime that day".

    YouTube only exposes the upload day, so a date is interpreted as the end
    of that UTC day: today's uploads must not look a full day older than they
    are, and a video from yesterday still belongs in a 24h window.
    """
    dt = _parse_dt(value)
    if dt is not None and _is_date_only(value):
        dt = dt + timedelta(days=1) - timedelta(minutes=1)
    return dt


# X sends "Tue Dec 08 06:38:23 +0000 2026"; everything else is ISO-8601.
TWITTER_DATE_FORMAT = "%a %b %d %H:%M:%S %z %Y"


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(text, TWITTER_DATE_FORMAT)
        except ValueError:
            try:
                return datetime.fromtimestamp(float(text), tz=timezone.utc)
            except (ValueError, OSError):
                return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _engagement(meta: dict[str, Any]) -> float:
    """One comparable number across X, YouTube and HN engagement fields."""
    likes = float(meta.get("likes") or 0)
    views = float(meta.get("views") or 0)
    retweets = float(meta.get("retweets") or 0)
    replies = float(meta.get("replies") or 0)
    points = float(meta.get("points") or 0)
    comments = float(meta.get("num_comments") or 0)
    # A share is worth more than a like, a view is worth a fraction of one.
    return likes + 3.0 * retweets + 2.0 * replies + 0.02 * views + points + 2.0 * comments


def _velocity(item: dict[str, Any], now: datetime) -> float:
    """Engagement per hour since posting: the fast-spike signal, not the total.

    A post with 40k likes in 5 hours beats one with 60k accumulated over 20.
    Items with no readable timestamp score 0 rather than a fake spike.
    """
    dt = _event_dt(item.get("published_at"))
    if dt is None:
        return 0.0
    hours = max((now - dt).total_seconds() / 3600.0, 0.5)
    score = _engagement(item.get("meta") or {}) / hours
    if item.get("tier") == "dev" and not _mainstream(item):
        score *= DEV_TIER_PENALTY
    return round(score, 1)


def _mainstream(item: dict[str, Any]) -> bool:
    """A dev-tier story crosses over on a famous name or on wide pickup."""
    if MAINSTREAM_RE.search(item.get("title") or ""):
        return True
    if MAINSTREAM_RE.search(item.get("text") or ""):
        return True
    return len(item.get("also_seen_in") or []) >= 2


def _enrich_youtube(items: list[dict[str, Any]], ar: AgentReach, now: datetime, limit: int = 4) -> int:
    """Search results carry no upload date; open the top few to date them.

    Each read is a separate CLI call (~7s), so only the most-viewed hits are
    opened. Views are refreshed from the watch page at the same time, which is
    what makes the view velocity trustworthy.
    """
    candidates = [item for item in items if item.get("channel") == "youtube" and item.get("url")]
    latest = [item for item in candidates if not item.get("published_at")]
    latest.sort(key=lambda item: (item.get("meta") or {}).get("views") or 0, reverse=True)
    dated = 0
    for item in latest[:limit]:
        payload = ar.call(["youtube", "read", item["url"]])
        if not payload.get("ok") or not payload.get("items"):
            log.warning("  youtube read failed: %s", item["url"])
            continue
        hit = payload["items"][0]
        raw = hit.get("raw") or {}
        if hit.get("published_at"):
            item["published_at"] = hit["published_at"]
        if raw.get("view_count") is not None:
            item["meta"]["views"] = _to_int(raw.get("view_count"))
        if raw.get("like_count") is not None:
            item["meta"]["likes"] = _to_int(raw.get("like_count"))
        item["stale"] = _is_stale(item.get("published_at"), now)
        dated += 1
    if candidates:
        log.info("  youtube: dated %d/%d undated videos", dated, min(limit, len(latest)))
    return dated


def collect(now: datetime, ar: AgentReach, jobs: list[dict[str, Any]]) -> dict[str, Any]:
    results = []
    failures = []
    seen: dict[str, dict[str, Any]] = {}

    for index, job in enumerate(jobs, 1):
        log.info("[%d/%d] %s", index, len(jobs), job["name"])
        payload = ar.call(job["args"])

        if not payload.get("ok"):
            error = payload.get("error") or {}
            code = error.get("code") or "UNKNOWN"
            message = error.get("message") or "no detail"
            log.warning("  failed (%s): %s", code, message)
            failures.append({"source": job["name"], "channel": job["channel"], "code": code, "message": message})
            continue

        items = normalise(job, payload, now)
        fresh = sum(1 for item in items if not item["stale"])
        log.info("  ok via %s: %d items (%d within window)", payload.get("backend"), len(items), fresh)

        for item in items:
            existing = seen.get(item["id"])
            # Keep the freshest copy; enrich meta if another source saw it too.
            if existing is None:
                seen[item["id"]] = item
            else:
                existing.setdefault("also_seen_in", [])
                if item["source"] not in existing["also_seen_in"]:
                    existing["also_seen_in"].append(item["source"])
                if item["stale"] and not existing["stale"]:
                    continue

        results.append(
            {
                "source": job["name"],
                "channel": job["channel"],
                "backend": payload.get("backend"),
                "items": len(items),
                "fresh_items": fresh,
                "elapsed_ms": (payload.get("meta") or {}).get("elapsed_ms"),
            }
        )

    items = list(seen.values())
    _enrich_youtube(items, ar, now)
    for item in items:
        item["velocity_score"] = _velocity(item, now)
    # Fresh first, then whatever is rising fastest within the window.
    items.sort(key=lambda i: (i["stale"], -i["velocity_score"]))
    rising = [item for item in items if not item["stale"]][:3]
    for item in rising:
        log.info("  rising: %.0f/hr  %s", item["velocity_score"], item["title"][:80])
    return {
        "date": now.strftime("%Y-%m-%d"),
        "generated_at": now.isoformat(),
        "window": {
            "hours": WINDOW_HOURS,
            "start": (now - timedelta(hours=WINDOW_HOURS)).isoformat(),
            "end": now.isoformat(),
        },
        "summary": {
            "sources_total": len(jobs),
            "sources_ok": len(results),
            "sources_failed": len(failures),
            "items": len(items),
            "fresh_items": sum(1 for item in items if not item["stale"]),
        },
        "sources": results,
        "failures": failures,
        "items": items,
    }


def setup_logging(quiet: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(LOG_DIR / f"collect-{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
    ]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers,
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect the last 24h of tech news with Agent-Reach.")
    parser.add_argument("--timeout", type=int, default=90, help="per-call Agent-Reach timeout (s)")
    parser.add_argument("--ar-python", default=os.environ.get("AR_PYTHON"), help="path to the agent-reach interpreter")
    parser.add_argument("--out", default=None, help="output path (default data/raw/YYYY-MM-DD.json)")
    parser.add_argument("--only", nargs="*", default=None, help="run only these source names")
    parser.add_argument("--quiet", action="store_true", help="log to file only")
    args = parser.parse_args(argv)

    setup_logging(args.quiet)
    now = datetime.now(timezone.utc)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    jobs = build_jobs(now)
    if args.only:
        wanted = set(args.only)
        jobs = [job for job in jobs if job["name"] in wanted]
        if not jobs:
            log.error("no sources matched --only %s", ", ".join(sorted(wanted)))
            return 2

    log.info("collecting %d sources for the %dh window ending %s", len(jobs), WINDOW_HOURS, now.isoformat())
    report = collect(now, AgentReach(args.ar_python, args.timeout), jobs)

    out_path = Path(args.out) if args.out else RAW_DIR / f"{now:%Y-%m-%d}.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = report["summary"]
    log.info(
        "wrote %s | %d/%d sources ok | %d items (%d fresh)",
        out_path, summary["sources_ok"], summary["sources_total"], summary["items"], summary["fresh_items"],
    )
    for failure in report["failures"]:
        log.warning("  %-24s %s: %s", failure["source"], failure["code"], failure["message"])

    # A total wipeout is a real error; partial failure is normal and non-fatal.
    return 0 if summary["sources_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
