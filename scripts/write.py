#!/usr/bin/env python3
"""Phase 4 writer: turn the day's brief into ready-to-shoot Reel scripts.

The system prompt is the project's writing skill, read verbatim from
skills/content-writer/SKILL.md; the user prompt is the day's brief from
data/context/YYYY-MM-DD.md.

After the first draft, a watchability gate audits every script for AI-sounding
filler, an over-long hook and weak Viewer-Analysis scores, and runs ONE
targeted rewrite pass on each failing script before anything is saved.

Input:  data/context/YYYY-MM-DD.md
Output: outputs/YYYY-MM-DD.md   (+ the pre-gate draft in logs/)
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
from datetime import datetime, timezone
from pathlib import Path

from triage import LLMError, load_env

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT).expanduser()
CONTEXT_DIR = DATA_DIR / "data" / "context"
OUTPUT_DIR = DATA_DIR / "outputs"
LOG_DIR = DATA_DIR / "logs"
SKILL_PATH = ROOT / "skills" / "content-writer" / "SKILL.md"

DEFAULT_SCRIPTS = 3
HOOK_WORD_LIMIT = 15
MIN_SCORE = 8

# Phrases that make a Reel sound like a generic AI summary instead of a person.
BANNED_CLICHES = (
    "in today's fast-paced world",
    "in today's world",
    "have you ever wondered",
    "let's dive in",
    "let's dive into",
    "game-changer",
    "game changer",
    "in this video",
    "buckle up",
    "without further ado",
    "in conclusion",
    "the future is here",
    "revolutionize",
    "revolutionizing",
    "unlock the power",
    "take it to the next level",
)

SCRIPT_HEADING = re.compile(r"(?m)^#\s*Script\s+(\d+)\s*[-–—]\s*(.+?)\s*$")

log = logging.getLogger("write")


# --------------------------------------------------------------------------- #
# Model call
# --------------------------------------------------------------------------- #
def chat_text(config: dict[str, str], system: str, user: str, timeout: int = 300, temperature: float = 0.6) -> str:
    """Call an OpenAI-compatible /chat/completions endpoint and return the text."""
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
        "temperature": temperature,
    }
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            content = (data["choices"][0]["message"]["content"] or "").strip()
            if not content:
                raise LLMError("model returned an empty message")
            return content
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            last_error = LLMError(f"HTTP {exc.code}: {detail}")
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except LLMError as exc:
            last_error = exc
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
            last_error = LLMError(f"{type(exc).__name__}: {exc}")
        if attempt < 3:
            wait = 3 * attempt
            log.warning("  LLM call failed (%s), retrying in %ds", last_error, wait)
            time.sleep(wait)

    raise LLMError(str(last_error))


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #
def load_skill() -> str:
    """The skill body, without its YAML front matter (that part is for triggers)."""
    if not SKILL_PATH.exists():
        raise LLMError(f"missing skill file: {SKILL_PATH}")
    text = SKILL_PATH.read_text(encoding="utf-8").strip()
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4 :].lstrip("\n")
    if not text:
        raise LLMError(f"skill file is empty: {SKILL_PATH}")
    return text


def build_user_prompt(brief: str, date_str: str, count: int) -> str:
    banned = "; ".join(BANNED_CLICHES[:6])
    return (
        f"TODAY'S BRIEF ({date_str}) - the only facts you may use:\n\n"
        f"{brief.strip()}\n\n"
        "---\n\n"
        f"Write today's ready-to-shoot Reel scripts from this brief.\n\n"
        f"- Pick the top {count} stories by the brief's viral potential, highest first.\n"
        "- Write ONE complete script per story, in the skill's exact Output format:\n"
        "  Topic, Research points, Script (labeled beats with their energy %),\n"
        "  Viewer analysis, Extras.\n"
        "- Every fact, number and source must come from this brief. Never invent,\n"
        "  estimate or look anything up outside it. If a detail is missing, leave it out.\n"
        "- Run the mandatory viewer analysis on every script and deliver the revised\n"
        "  version, not the first draft.\n"
        "- Put each script under a `# Script N - <headline>` heading, separated by `---`.\n"
        "- Keep each script 45-60 seconds spoken, in the skill's voice and structure.\n\n"
        "SPOKEN-WORD RULES (these are hard requirements):\n"
        "- The first spoken line of the HOOK must be under 15 words and land inside\n"
        "  the first 3 seconds. A visual pattern-interrupt comes with it.\n"
        "- Short sentences a person can say in one breath. One idea per line.\n"
        "- No AI filler. Never write: " + banned + ", or any similar opener.\n"
        "- Start on the story, not on a greeting or a question about the viewer.\n"
        "- Viewer analysis Hook and Retention scores must be 8/10 or higher; if you\n"
        "  cannot honestly score them that high, rewrite the script until you can.\n"
    )


def build_rewrite_prompt(section: dict, issues: list[str], count: int) -> str:
    problems = "\n".join(f"- {issue}" for issue in issues)
    return (
        f"Rewrite ONE of today's {count} Reel scripts. It failed the watchability gate.\n\n"
        f"Problems to fix (change nothing else):\n{problems}\n\n"
        "CURRENT SCRIPT:\n"
        f"# Script {section['num']} - {section['title']}\n\n{section['body']}\n\n"
        "---\n\n"
        "RULES:\n"
        "- Keep every fact, number, quote and source exactly as it is. Add no new facts.\n"
        "- Keep the skill's format: same headings, same beats, same energy labels.\n"
        "- Rewrite the HOOK so its first spoken line is well under 15 words and lands\n"
        "  in the first 3 seconds, with a visual pattern-interrupt.\n"
        "- Cut filler and anything that sounds like a generic AI summary. Short lines,\n"
        "  one breath each, 6th-grade words.\n"
        f"- Never use these phrases: {', '.join(BANNED_CLICHES)}.\n"
        "- Re-score Viewer analysis honestly; Hook and Retention must be 8/10 or higher.\n"
        f"- Return ONLY the corrected section, starting with "
        f"`# Script {section['num']} - {section['title']}`. No commentary, no fences.\n"
    )


# --------------------------------------------------------------------------- #
# Watchability gate
# --------------------------------------------------------------------------- #
def split_scripts(text: str) -> tuple[str, list[dict]]:
    """Split generated output into (preamble, [{num, title, body}])."""
    text = text.replace("\r\n", "\n")
    matches = list(SCRIPT_HEADING.finditer(text))
    if not matches:
        return text.strip(), []
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        body = re.sub(r"\n---\s*$", "", body).strip()
        sections.append({"num": int(match.group(1)), "title": match.group(2).strip(), "body": body})
    return text[: matches[0].start()].strip(), sections


def join_scripts(preamble: str, sections: list[dict]) -> str:
    body = "\n\n---\n\n".join(
        f"# Script {section['num']} - {section['title']}\n\n{section['body']}" for section in sections
    )
    return f"{preamble}\n\n{body}" if preamble else body


def _hook_text(body: str) -> str | None:
    """The spoken words of the HOOK beat, with visual notes removed."""
    lines = body.splitlines()
    start = next((index for index, line in enumerate(lines) if "HOOK" in line.upper()), None)
    if start is None:
        return None
    block: list[str] = []
    for line in lines[start + 1 :]:
        if "PEAK" in line.upper():
            break
        block.append(line)
    text = " ".join(block)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = text.replace("Spoken:", " ").replace("**", " ")
    return " ".join(text.split())


def hook_word_count(body: str) -> int | None:
    text = _hook_text(body)
    if not text:
        return None
    first_sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return len(first_sentence.split())


def viewer_scores(body: str) -> dict[str, float]:
    scores: dict[str, float] = {}
    for label in ("Hook", "Clarity", "Retention", "Shareability", "Trust"):
        match = re.search(rf"{label}\W{{0,6}}(\d+(?:\.\d+)?)\s*/\s*10", body, re.IGNORECASE)
        if match:
            scores[label.lower()] = float(match.group(1))
    return scores


def audit_script(section: dict) -> list[str]:
    """Everything that would make a scrolling viewer leave, in plain words."""
    body = section["body"]
    issues: list[str] = []

    lowered = body.lower()
    for phrase in BANNED_CLICHES:
        if phrase in lowered:
            issues.append(f'AI cliché "{phrase}"')

    words = hook_word_count(body)
    if words is None:
        issues.append("no spoken HOOK line found")
    elif words >= HOOK_WORD_LIMIT:
        issues.append(f"hook is {words} words (must be under {HOOK_WORD_LIMIT})")

    scores = viewer_scores(body)
    if not scores:
        issues.append("no Viewer Analysis scores")
    for key in ("hook", "retention"):
        value = scores.get(key)
        if value is None:
            issues.append(f"missing {key.title()} score")
        elif value < MIN_SCORE:
            issues.append(f"{key.title()} {value:g}/10 is below {MIN_SCORE}/10")

    return issues


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    return text.strip()


def revise_section(config: dict[str, str], skill: str, section: dict, issues: list[str], count: int) -> dict:
    """One targeted rewrite; falls back to the original if the model goes off-format."""
    raw = _strip_fences(chat_text(config, skill, build_rewrite_prompt(section, issues, count), temperature=0.4))
    _, revised = split_scripts(raw)
    if not revised:
        log.warning("  script %d: rewrite came back without a '# Script' heading; keeping the draft", section["num"])
        return section
    section_out = revised[0]
    section_out["num"] = section["num"]  # keep the original ordering/numbering
    return section_out


def apply_gate(config: dict[str, str], skill: str, text: str, count: int) -> tuple[str, list[str]]:
    """Audit every script and rewrite the failing ones exactly once."""
    preamble, sections = split_scripts(text)
    if not sections:
        log.warning("gate skipped: the draft has no '# Script N' sections")
        return text, []

    notes: list[str] = []
    failures = 0
    for section in sections:
        issues = audit_script(section)
        if not issues:
            log.info("gate: script %d passes (%s)", section["num"], _score_summary(section["body"]))
            continue
        failures += 1
        log.warning("gate: script %d failed -> %s", section["num"], "; ".join(issues))
        revised = revise_section(config, skill, section, issues, count)
        remaining = audit_script(revised)
        section.clear()
        section.update(revised)
        if remaining:
            log.warning("  script %d: still flagged after rewrite -> %s", section["num"], "; ".join(remaining))
        else:
            log.info("  script %d: rewrite cleared all flags (%s)", section["num"], _score_summary(section["body"]))
        notes.append(
            f"script {section['num']}: " + ("; ".join(issues) if not remaining else f"{'; '.join(issues)} (remaining: {'; '.join(remaining)})")
        )

    log.info("gate: %d/%d scripts rewritten", failures, len(sections))
    return join_scripts(preamble, sections), notes


def _score_summary(body: str) -> str:
    scores = viewer_scores(body)
    if not scores:
        return "no scores"
    return " / ".join(f"{key.title()} {value:g}" for key, value in scores.items())


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def render_output(date_str: str, scripts_md: str, count: int) -> str:
    now = datetime.now(timezone.utc)
    return (
        f"# Reel Scripts - {date_str}\n\n"
        f"_{count} scripts · generated {now:%Y-%m-%d %H:%M} UTC from the {date_str} brief_\n\n"
        f"{scripts_md.strip()}\n"
    )


def setup_logging(quiet: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(LOG_DIR / f"write-{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
    ]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", handlers=handlers, force=True
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turn the day's brief into Reel scripts.")
    parser.add_argument("--date", default=None, help="date to process (default: today, UTC)")
    parser.add_argument("--brief", default=None, help="brief file (default data/context/YYYY-MM-DD.md)")
    parser.add_argument("--limit", type=int, default=DEFAULT_SCRIPTS, help="how many stories to script")
    parser.add_argument("--dry-run", action="store_true", help="print prompts but do not call the model")
    parser.add_argument("--quiet", action="store_true", help="log to file only")
    args = parser.parse_args(argv)

    setup_logging(args.quiet)
    date_str = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    brief_path = Path(args.brief) if args.brief else CONTEXT_DIR / f"{date_str}.md"
    count = max(1, args.limit)

    if not brief_path.exists():
        log.error("no brief at %s - run scripts/triage.py first", brief_path)
        return 2
    brief = brief_path.read_text(encoding="utf-8")

    try:
        skill = load_skill()
    except LLMError as exc:
        log.error("%s", exc)
        return 2

    user_prompt = build_user_prompt(brief, date_str, count)
    log.info("brief %s (%d chars) | skill %s (%d chars) | %d scripts",
             brief_path.name, len(brief), SKILL_PATH.name, len(skill), count)

    if args.dry_run:
        print("=" * 70)
        print("SYSTEM PROMPT")
        print("=" * 70)
        print(skill)
        print("=" * 70)
        print(f"USER PROMPT ({len(user_prompt)} chars)")
        print("=" * 70)
        print(user_prompt)
        return 0

    config = load_env()
    log.info("calling %s", config.get("LLM_MODEL") or "(no model set)")
    try:
        draft = chat_text(config, skill, user_prompt)
    except LLMError as exc:
        log.error("write failed: %s", exc)
        return 1

    # The pre-gate draft is kept so the gate's changes can be reviewed.
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    draft_path = LOG_DIR / f"write-draft-{date_str}.md"
    draft_path.write_text(draft, encoding="utf-8")

    polished, notes = apply_gate(config, skill, draft, count)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / f"{date_str}.md"
    out_path.write_text(render_output(date_str, polished, count), encoding="utf-8")

    log.info("wrote %s | %d words across %d scripts | draft: %s",
             out_path, len(polished.split()), count, draft_path.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
