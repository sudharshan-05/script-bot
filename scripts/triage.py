#!/usr/bin/env python3
"""Phase 3 triage: turn a day of raw items into a ranked, deduplicated brief.

Uses an OpenAI-compatible chat endpoint to cluster duplicate coverage, drop
anything already covered in the last week of history, and keep the strongest
5-8 stories with facts, a "why it matters" line and source URLs.

Each story is scored 1-10 for viral Reel potential, grouped into one of the
four hot-topic categories, and given a one-line hook for the first 3 seconds
of a Reel.

Input:  data/raw/YYYY-MM-DD.json
Output: data/context/YYYY-MM-DD.md  (+ updated data/history.json)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser()
RAW_DIR = DATA_DIR / "data" / "raw"
CONTEXT_DIR = DATA_DIR / "data" / "context"
HISTORY_PATH = DATA_DIR / "data" / "history.json"
LOG_DIR = DATA_DIR / "logs"

CATEGORY_ORDER = (
    "Viral Controversy / Drama",
    "Mind-Blowing AI / Tech",
    "Startup Money & Power",
    "Breaking Launches",
)
DEFAULT_CATEGORY = "Mind-Blowing AI / Tech"
MIN_STORIES = 5
MAX_STORIES = 8
HISTORY_DAYS = 7
SNIPPET_CHARS = 240

log = logging.getLogger("triage")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_env(path: Path | None = None) -> dict[str, str]:
    """Minimal .env reader: keeps secrets out of the shell and out of git."""
    path = path or ROOT / ".env"
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


class LLMError(RuntimeError):
    pass


def chat_json(config: dict[str, str], system: str, user: str, timeout: int = 180) -> dict[str, Any]:
    """Call an OpenAI-compatible /chat/completions endpoint and parse JSON back."""
    api_key = config.get("LLM_API_KEY")
    model = config.get("LLM_MODEL") or "gpt-4o-mini"
    base_url = (config.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    if not api_key:
        raise LLMError("LLM_API_KEY is not set (add it to .env)")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
            return _extract_json(content)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            last_error = LLMError(f"HTTP {exc.code}: {detail}")
            # 429/5xx are worth retrying; 4xx are our own bug.
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except LLMError as exc:
            # Malformed output (prose instead of JSON) is worth one more try.
            last_error = exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            last_error = LLMError(f"{type(exc).__name__}: {exc}")
        if attempt < 3:
            wait = 2 * attempt
            log.warning("  LLM call failed (%s), retrying in %ds", last_error, wait)
            time.sleep(wait)

    raise LLMError(str(last_error))


def _extract_json(text: str) -> dict[str, Any]:
    """Models wrap JSON in prose or fences; take the outermost object."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMError("model did not return JSON")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise LLMError("model returned JSON that is not an object")
    return parsed


# --------------------------------------------------------------------------- #
# Candidates and history
# --------------------------------------------------------------------------- #
def build_candidates(raw: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """Fresh items only, fastest-rising first, minus obvious dev-only noise."""
    fresh = [item for item in raw.get("items", []) if not item.get("stale")]

    kept = [item for item in fresh if not _niche_dev(item)]
    rejected = len(fresh) - len(kept)
    if rejected:
        log.info("pre-filter: dropped %d niche developer story(s)", rejected)
    if not kept:  # never starve the model on a quiet day
        kept = fresh

    def score(item: dict[str, Any]) -> float:
        velocity = item.get("velocity_score")
        if velocity is not None:
            return float(velocity)
        meta = item.get("meta") or {}
        points = meta.get("points") or meta.get("stargazers_count") or 0
        comments = meta.get("num_comments") or 0
        return float(points) + 2.0 * float(comments)

    kept.sort(key=score, reverse=True)
    return kept[:limit]


NICHE_DEV_RE = re.compile(
    r"\b(kernel|ipv6|tcp|libc|glibc|compiler|segfault|syscall|patch release|"
    r"regression|dependency|unit test|refactor|api client|sdk v?\d|"
    r"release v?\d+\.\d+|cve-\d+|rfc \d+|self-host|helm chart)\b",
    re.IGNORECASE,
)
MAINSTREAM_RE = re.compile(
    r"\b(apple|iphone|android|google|gemini|openai|chatgpt|anthropic|claude|meta|"
    r"facebook|instagram|whatsapp|microsoft|windows|tesla|spacex|nvidia|amazon|tiktok|"
    r"samsung|netflix|spotify|uber|elon musk|sam altman|youtube)\b",
    re.IGNORECASE,
)


def _niche_dev(item: dict[str, Any]) -> bool:
    """Backstop for the prompt's hard-reject list: kernel/library churn.

    A famous brand or a genuinely fast-rising item is never filtered here, so
    a consumer-facing security story still gets through.
    """
    title = item.get("title") or ""
    if MAINSTREAM_RE.search(title):
        return False
    if float(item.get("velocity_score") or 0) >= 200:
        return False
    return bool(NICHE_DEV_RE.search(title))


def format_candidates(candidates: list[dict[str, Any]]) -> str:
    lines = []
    for index, item in enumerate(candidates, 1):
        meta = item.get("meta") or {}
        signal = []
        if item.get("velocity_score") is not None:
            signal.append(f"velocity {float(item['velocity_score']):.0f}/hr")
        if meta.get("likes"):
            signal.append(f"{meta['likes']} likes")
        if meta.get("views"):
            signal.append(f"{meta['views']} views")
        if meta.get("retweets"):
            signal.append(f"{meta['retweets']} reposts")
        if meta.get("replies"):
            signal.append(f"{meta['replies']} replies")
        if meta.get("points"):
            signal.append(f"{meta['points']} pts")
        if meta.get("num_comments"):
            signal.append(f"{meta['num_comments']} comments")
        if meta.get("stargazers_count"):
            signal.append(f"{meta['stargazers_count']} stars")
        snippet = " ".join((item.get("text") or "").split())[:SNIPPET_CHARS]
        lines.append(
            f"[{index}] ({item.get('category')} | {item.get('channel')}/{item.get('source')} | "
            f"{(item.get('published_at') or '')[:16]}"
            f"{' | ' + ', '.join(signal) if signal else ''})\n"
            f"    title: {item.get('title')}\n"
            f"    url: {item.get('url')}\n"
            + (f"    note: {snippet}\n" if snippet else "")
        )
    return "\n".join(lines)


def load_history() -> list[dict[str, Any]]:
    if not HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.warning("history file is corrupt; starting fresh")
        return []
    return data if isinstance(data, list) else []


def recent_headlines(
    history: list[dict[str, Any]], days: int = HISTORY_DAYS, exclude_date: str | None = None
) -> list[str]:
    """Headlines from the last `days`, minus the day being regenerated."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date()
    headlines: list[str] = []
    for entry in history:
        if exclude_date and entry.get("date") == exclude_date:
            continue
        try:
            entry_date = datetime.strptime(entry.get("date", ""), "%Y-%m-%d").date()
        except ValueError:
            continue
        if entry_date >= cutoff:
            headlines.extend(entry.get("headlines") or [])
    return headlines


def save_history(history: list[dict[str, Any]], date_str: str, headlines: list[str]) -> int:
    """Upsert today's entry, then prune anything older than the window."""
    history = [entry for entry in history if entry.get("date") != date_str]
    history.append({"date": date_str, "headlines": headlines})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)).date()
    kept = []
    for entry in history:
        try:
            entry_date = datetime.strptime(entry.get("date", ""), "%Y-%m-%d").date()
        except ValueError:
            continue
        if entry_date >= cutoff:
            kept.append(entry)
    kept.sort(key=lambda entry: entry.get("date", ""))
    HISTORY_PATH.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(kept)


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """You are the editor of a daily short-form video brief. The audience is a
broad tech/AI audience scrolling Instagram Reels and YouTube Shorts. They are
NOT developers: nobody wants a kernel patch, a library release or a B2B SaaS
round. Your job is a HIGH-VIEW REEL FILTER, not an industry-impact ranking.

HARD REJECT (never select these, even when they are real news):
- Niche backend/developer stories: kernel patches, CVEs with no consumer angle,
  minor library or framework releases, CLI tooling, compilers, benchmarks,
  infrastructure/DevOps changes.
- Enterprise/B2B stories without an everyday consumer consequence: small
  vendor partnerships, B2B SaaS funding under $500M, procurement deals,
  "company adopts X internally" posts.
- Research papers with no demo and no product.
Keep one of these ONLY if it has a MASSIVE consumer angle (it touches normal
people's phones, jobs, privacy or money, or a household brand is involved) and
say that angle explicitly in the facts.

PRIORITISE stories that hit at least 2 of these 4 VIEW DRIVERS:
1. Everyday Impact - affects normal people's phones, jobs, privacy or money.
2. Visual Demo / Proof - there is a mind-blowing clip, UI or before/after
   comparison to show on screen.
3. Comment-Bait / Debate - people will immediately take sides and argue.
4. Big Name + Big Stakes - a household brand or person (Apple, OpenAI, Google,
   Meta, Elon, Nvidia, Instagram, Microsoft, Tesla) or a huge dollar/user
   number.

Candidates carry velocity_score = engagement per hour since posting. Treat it
as the spike signal: 40k likes in 5 hours is a much stronger pick than 60k
likes accumulated over 20 hours. Prefer fresh, fast-rising stories.

Other rules:
- Merge items that cover the same underlying event into ONE story. Prefer the
  strongest source and list the others as supporting URLs.
- Drop anything already covered in the recent-headlines list, and anything
  that is not a genuine tech story (personal projects, promo posts).
- Do not invent facts or numbers. Every fact must come from the candidate text
  or title. Give 2-4 concrete facts per story: what happened, who, numbers if
  known.
- Sort each story into exactly one category:
  "Viral Controversy / Drama" (fights, backlash, bans, feuds, failures,
  lawsuits, regulation).
  "Mind-Blowing AI / Tech" (capability jumps, demos, "the machine can do
  WHAT?" moments, security flaws that hit normal users).
  "Startup Money & Power" (big funding, valuations, acquisitions, IPOs,
  layoffs, founder power plays).
  "Breaking Launches" (new models, devices, products, open-source drops).
- viral_score 1-10 for stop-the-scroll likelihood on a phone, weighted by the
  view drivers rather than raw vote counts. 10 = people are already arguing.
- viral_angle: ONE sentence under 18 words, the hook for the first 3 seconds.
  Curiosity gap, no "in this video", no hashtags, no emoji, no clickbait lies.
- spike_reason: why this is blowing up TODAY, citing the observable signal
  ("about 40k likes in 6 hours on X", "1.2M views in 18 hours on YouTube").
  Use the engagement numbers shown in the candidates. If a candidate shows no
  engagement numbers, describe the urgency of the news instead and NEVER
  invent a number.
- comment_bait: the exact polarising question or take to put on screen / in
  the caption that will start an argument in the comments. One sentence.
- visual_hook: the exact clip, screenshot or demo for the first 3 seconds. Be
  concrete: "the 8-second robot hand folding laundry clip", not "robot video".
- view_drivers: the ones it hits, 1-4 items, using these exact labels:
  "Everyday Impact", "Visual Demo / Proof", "Comment-Bait / Debate",
  "Big Name + Big Stakes".
- Order stories by viral_score, highest first.
- Return between {min_stories} and {max_stories} stories. Fewer only if the
  day truly has less real news.

Return ONLY a JSON object, no prose, in exactly this shape:
{{
  "stories": [
    {{
      "headline": "short factual headline, no clickbait",
      "category": "Viral Controversy / Drama" | "Mind-Blowing AI / Tech" | "Startup Money & Power" | "Breaking Launches",
      "viral_score": 9,
      "view_drivers": ["Everyday Impact", "Big Name + Big Stakes"],
      "viral_angle": "one-line hook for the first 3 seconds of a Reel",
      "spike_reason": "why it is spiking today, with the engagement evidence",
      "comment_bait": "the polarising question to ask in the caption",
      "visual_hook": "the exact clip/screenshot for the first 3 seconds",
      "facts": ["2-4 concrete facts: what happened, who, numbers if known"],
      "why_it_matters": "1-2 sentences on the consequence for viewers",
      "source_ids": [1, 4]
    }}
  ]
}}"""


def build_user_prompt(candidates: list[dict[str, Any]], history: list[str]) -> str:
    history_block = "\n".join(f"- {headline}" for headline in history) or "- (nothing covered recently)"
    return (
        f"RECENT HEADLINES (already covered, do not repeat):\n{history_block}\n\n"
        f"CANDIDATE ITEMS ({len(candidates)}):\n{format_candidates(candidates)}\n\n"
        f"Select and write the brief as JSON with {MIN_STORIES}-{MAX_STORIES} stories."
    )


# --------------------------------------------------------------------------- #
# Validation and rendering
# --------------------------------------------------------------------------- #
def validate_stories(payload: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_stories = payload.get("stories")
    if not isinstance(raw_stories, list):
        raise LLMError("response has no 'stories' list")

    stories = []
    for raw in raw_stories:
        if not isinstance(raw, dict):
            continue
        headline = str(raw.get("headline") or "").strip()
        if not headline:
            continue

        category = normalize_category(raw.get("category") or raw.get("tag"))

        try:
            viral_score = int(round(float(raw.get("viral_score"))))
        except (TypeError, ValueError):
            viral_score = 5
        viral_score = max(1, min(10, viral_score))

        viral_angle = _clean_line(raw.get("viral_angle") or raw.get("hook"))
        view_drivers = clean_drivers(raw.get("view_drivers") or raw.get("drivers"))
        spike_reason = _clean_line(raw.get("spike_reason") or raw.get("why_now"))
        comment_bait = _clean_line(raw.get("comment_bait") or raw.get("debate"))
        visual_hook = _clean_line(raw.get("visual_hook") or raw.get("visual"))

        facts = [str(fact).strip() for fact in (raw.get("facts") or []) if str(fact).strip()][:4]
        # Resolve URLs through source_ids so they always exist in the raw data.
        urls: list[str] = []
        for source_id in raw.get("source_ids") or []:
            try:
                item = candidates[int(source_id) - 1]
            except (ValueError, TypeError, IndexError):
                continue
            if item.get("url") and item["url"] not in urls:
                urls.append(item["url"])
        for url in raw.get("urls") or []:
            if isinstance(url, str) and url.startswith("http") and url not in urls:
                urls.append(url)

        stories.append(
            {
                "headline": headline,
                "category": category,
                "viral_score": viral_score,
                "viral_angle": viral_angle,
                "view_drivers": view_drivers,
                "spike_reason": spike_reason,
                "comment_bait": comment_bait,
                "visual_hook": visual_hook,
                "facts": facts,
                "why_it_matters": str(raw.get("why_it_matters") or "").strip(),
                "urls": urls,
            }
        )

    if not stories:
        raise LLMError("model returned no usable stories")

    # The reel filter: a story needs at least two view drivers. Drop the rest
    # only when enough stronger stories remain (a thin day still fills a brief).
    passed = [story for story in stories if len(story["view_drivers"]) >= 2]
    if len(passed) >= MIN_STORIES:
        for story in stories:
            if story not in passed:
                log.warning(
                    "  dropped (fewer than 2 view drivers): %s", story["headline"]
                )
        stories = passed
    elif len(passed) < len(stories):
        log.warning(
            "  %d story(s) hit fewer than 2 view drivers, but only %d qualified stories; keeping all",
            len(stories) - len(passed), len(passed),
        )

    stories.sort(
        key=lambda story: (story["viral_score"], len(story["view_drivers"])), reverse=True
    )
    if len(stories) > MAX_STORIES:
        stories = stories[:MAX_STORIES]
    return stories


VIEW_DRIVERS = (
    "Everyday Impact",
    "Visual Demo / Proof",
    "Comment-Bait / Debate",
    "Big Name + Big Stakes",
)

# Loose matching so "visual demo", "demo" and full labels all resolve.
_DRIVER_HINTS = {
    "Everyday Impact": ("everyday", "consumer", "daily", "jobs", "privacy", "money", "phone"),
    "Visual Demo / Proof": ("visual", "demo", "proof", "clip", "comparison"),
    "Comment-Bait / Debate": ("comment", "debate", "bait", "argument", "polaris"),
    "Big Name + Big Stakes": ("big name", "stakes", "famous", "brand"),
}


def clean_drivers(value: Any) -> list[str]:
    """Map whatever the model called the drivers onto the four canonical ones."""
    if isinstance(value, str):
        value = [part for part in re.split(r"[,;/]", value)]
    if not isinstance(value, list):
        return []
    drivers: list[str] = []
    for raw in value:
        text = str(raw or "").strip().lower()
        if not text:
            continue
        match = next((label for label in VIEW_DRIVERS if label.lower() == text), None)
        if match is None:
            match = next(
                (label for label, hints in _DRIVER_HINTS.items() if any(hint in text for hint in hints)),
                None,
            )
        if match and match not in drivers:
            drivers.append(match)
    return drivers


def normalize_category(value: Any) -> str:
    """Map the model's category (or a legacy tag) onto the four hot topics."""
    text = str(value or "").strip().lower()
    if any(word in text for word in ("controvers", "drama", "backlash")):
        return "Viral Controversy / Drama"
    if "launch" in text or "release" in text or "breaking" in text:
        return "Breaking Launches"
    if any(word in text for word in ("money", "power", "startup", "funding", "valuation")):
        return "Startup Money & Power"
    if any(word in text for word in ("ai", "artificial intelligence", "tech", "mind")):
        return "Mind-Blowing AI / Tech"
    for category in CATEGORY_ORDER:
        if category.lower() == text:
            return category
    return DEFAULT_CATEGORY


def _clean_line(value: Any) -> str:
    """One tidy line: collapse whitespace, strip wrapping quotes and emoji noise."""
    text = " ".join(str(value or "").split())
    return text.strip().strip("\"'“”‘’").strip()


def render_brief(date_str: str, stories: list[dict[str, Any]], raw: dict[str, Any]) -> str:
    summary = raw.get("summary") or {}
    now = datetime.now(timezone.utc)
    used = [category for category in CATEGORY_ORDER if any(s["category"] == category for s in stories)]
    lines = [
        f"# Tech Brief — {date_str}",
        "",
        f"_{len(stories)} stories across {len(used)} hot topics · grouped by hot topic, "
        f"highest viral score first · compiled {now:%Y-%m-%d %H:%M} UTC from "
        f"{summary.get('fresh_items', '?')} fresh items across "
        f"{summary.get('sources_ok', '?')} sources_",
        "",
    ]
    index = 0
    for category in CATEGORY_ORDER:
        group = [story for story in stories if story["category"] == category]
        if not group:
            continue
        lines.append(f"## {category}")
        lines.append("")
        for story in group:
            index += 1
            lines.append(f"### {index}. {story['headline']}")
            lines.append("")
            lines.append(f"**Viral Potential:** {story['viral_score']}/10")
            lines.append("")
            if story["view_drivers"]:
                lines.append(f"**View Drivers:** {', '.join(story['view_drivers'])}")
                lines.append("")
            if story["viral_angle"]:
                lines.append(f"**Viral Angle / Hook:** {story['viral_angle']}")
                lines.append("")
            if story["spike_reason"]:
                lines.append(f"**Spike Reason:** {story['spike_reason']}")
                lines.append("")
            if story["comment_bait"]:
                lines.append(f"**Comment-Bait Angle:** {story['comment_bait']}")
                lines.append("")
            if story["visual_hook"]:
                lines.append(f"**Visual Hook Suggestion:** {story['visual_hook']}")
                lines.append("")
            if story["facts"]:
                lines.append("**Facts**")
                lines.extend(f"- {fact}" for fact in story["facts"])
                lines.append("")
            if story["why_it_matters"]:
                lines.append("**Why it matters**")
                lines.append("")
                lines.append(story["why_it_matters"])
                lines.append("")
            if story["urls"]:
                lines.append("**Sources**")
                lines.extend(f"- <{url}>" for url in story["urls"])
                lines.append("")
            lines.append("---")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def setup_logging(quiet: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(LOG_DIR / f"triage-{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
    ]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", handlers=handlers, force=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Triage a day of raw items into a ranked brief.")
    parser.add_argument("--date", default=None, help="date to process (default: today, UTC)")
    parser.add_argument("--input", default=None, help="raw file (default data/raw/YYYY-MM-DD.json)")
    parser.add_argument("--limit", type=int, default=80, help="max candidate items sent to the model")
    parser.add_argument("--dry-run", action="store_true", help="build the prompt but do not call the model")
    parser.add_argument("--quiet", action="store_true", help="log to file only")
    args = parser.parse_args(argv)

    setup_logging(args.quiet)
    date_str = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw_path = Path(args.input) if args.input else RAW_DIR / f"{date_str}.json"

    if not raw_path.exists():
        log.error("no raw file at %s — run scripts/collect.py first", raw_path)
        return 2
    raw = json.loads(raw_path.read_text(encoding="utf-8"))

    candidates = build_candidates(raw, args.limit)
    if not candidates:
        log.error("no fresh items to triage in %s", raw_path)
        return 1

    history = load_history()
    history_headlines = recent_headlines(history, exclude_date=date_str)
    user_prompt = build_user_prompt(candidates, history_headlines)
    log.info("%d candidates (%d recent headlines suppressed)", len(candidates), len(history_headlines))

    if args.dry_run:
        system_prompt = SYSTEM_PROMPT.format(min_stories=MIN_STORIES, max_stories=MAX_STORIES)
        print("=" * 70)
        print("SYSTEM PROMPT")
        print("=" * 70)
        print(system_prompt)
        print("=" * 70)
        print(f"USER PROMPT ({len(user_prompt)} chars)")
        print("=" * 70)
        print(user_prompt)
        return 0

    config = load_env()
    log.info("calling %s", config.get("LLM_MODEL") or "(no model set)")
    try:
        payload = chat_json(
            config,
            SYSTEM_PROMPT.format(min_stories=MIN_STORIES, max_stories=MAX_STORIES),
            user_prompt,
        )
        stories = validate_stories(payload, candidates)
    except LLMError as exc:
        log.error("triage failed: %s", exc)
        return 1

    if len(stories) < MIN_STORIES:
        log.warning("model returned %d stories (fewer than %d)", len(stories), MIN_STORIES)

    CONTEXT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = CONTEXT_DIR / f"{date_str}.md"
    out_path.write_text(render_brief(date_str, stories, raw), encoding="utf-8")

    kept = save_history(history, date_str, [story["headline"] for story in stories])
    log.info("wrote %s | %d stories | history holds %d days", out_path, len(stories), kept)
    for index, story in enumerate(stories, 1):
        log.info(
            "  %d. [%d/10 · %s] %s",
            index,
            story["viral_score"],
            story["category"],
            story["headline"],
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
