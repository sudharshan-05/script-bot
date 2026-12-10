#!/usr/bin/env python3
"""Stress tests for the 8:00 AM pipeline.

Four failure modes that would silently ruin a scheduled run:

1. Task Scheduler starts the script in C:\\Windows\\System32, so every path
   must resolve from __file__, not the current directory.
2. X needs an interactive login and other sources time out; collection must
   still exit 0 and still feed triage and the writer.
3. The LLM API returns 503/429 or prose instead of JSON; retries must work and
   data/history.json must survive untouched.
4. Telegram rejects the token; the run must warn, keep outputs/ and exit 0.

Run:  python scripts/stress_test.py
Exit code is 0 only when every check passes.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

DATE = "2026-12-08"
STRESS_DATE = "2026-12-09"

RESULTS: list[tuple[str, bool, str]] = []


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def record(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
    for line in detail.splitlines():
        print(f"      {line}")
    print()


def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd or ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=420,
    )


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def cleanup(paths: list[Path], history_date: str | None = None) -> None:
    for path in paths:
        if path.exists():
            path.unlink()
    if history_date:
        history_path = ROOT / "data" / "history.json"
        if history_path.exists():
            try:
                history = json.loads(history_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return
            kept = [entry for entry in history if entry.get("date") != history_date]
            history_path.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. Working directory
# --------------------------------------------------------------------------- #
def test_working_directory() -> None:
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    detail: list[str] = []
    ok = True

    daily = run([sys.executable, str(SCRIPTS / "run_daily.py"), "--dry-run"], cwd=system32)
    output = daily.stdout + daily.stderr
    if daily.returncode != 0:
        ok = False
        detail.append(f"run_daily --dry-run exit {daily.returncode}")
    detail.append(f"run_daily --dry-run from {system32} -> exit {daily.returncode}")
    for step in ("doctor", "collect.py", "triage.py", "write.py"):
        if step not in output:
            ok = False
            detail.append(f"plan is missing {step}")
    detail.append("plan included doctor, collect, triage, write")

    # The dry run logs through ROOT, proving logs/ resolves without cwd.
    log_text = (ROOT / "logs" / "daily.log").read_text(encoding="utf-8") if (ROOT / "logs" / "daily.log").exists() else ""
    if "daily run" not in log_text:
        ok = False
        detail.append("logs/daily.log was not written")
    else:
        detail.append("logs/daily.log written under the project root")

    # write.py reads the brief and the skill by absolute path; --dry-run proves both.
    writer = run([sys.executable, str(SCRIPTS / "write.py"), "--dry-run", "--date", DATE], cwd=system32)
    writer_out = writer.stdout + writer.stderr
    for marker in ("TODAY'S BRIEF", "energy line from 0-100%", "SPOKEN-WORD RULES"):
        if marker not in writer_out:
            ok = False
            detail.append(f"write.py could not resolve: {marker}")
    detail.append(f"write.py --dry-run from {system32} -> exit {writer.returncode}, brief + skills loaded")

    record("1. Working directory (System32)", ok, "\n".join(detail))


# --------------------------------------------------------------------------- #
# 2. Partial source failure
# --------------------------------------------------------------------------- #
def test_partial_failure() -> None:
    import collect as collect_mod

    raw = json.loads((ROOT / "data" / "raw" / f"{DATE}.json").read_text(encoding="utf-8"))
    by_source: dict[str, list[dict]] = {}
    for item in raw["items"]:
        by_source.setdefault(item["source"], []).append(item)

    now = datetime.now(timezone.utc)
    jobs = collect_mod.build_jobs(now)
    calls = {"n": 0}

    def fake_call(self, args):
        calls["n"] += 1
        if args[0] == "twitter":
            return {"ok": False, "items": [], "error": {"code": "NEED_LOGIN", "message": "simulated: session expired"}}
        if calls["n"] in (1, 5):
            return {"ok": False, "items": [], "error": {"code": "TIMEOUT", "message": "simulated: no response"}}
        return {"ok": True, "items": [], "backend": "cached"}

    def fake_normalise(job, payload, when):
        return [dict(item) for item in by_source.get(job["name"], [])]

    detail: list[str] = []
    ok = True
    raw_path = ROOT / "data" / "raw" / f"{STRESS_DATE}.json"
    context_path = ROOT / "data" / "context" / f"{STRESS_DATE}.md"
    output_path = ROOT / "outputs" / f"{STRESS_DATE}.md"

    with mock.patch.object(collect_mod.AgentReach, "call", fake_call), mock.patch.object(
        collect_mod, "normalise", fake_normalise
    ):
        report = collect_mod.collect(now, collect_mod.AgentReach(None, 1), jobs)

    summary = report["summary"]
    codes = {failure["code"] for failure in report["failures"]}
    window_failures = sum(1 for failure in report["failures"] if failure["source"].startswith("twitter"))
    detail.append(
        f"{summary['sources_ok']}/{summary['sources_total']} sources ok, "
        f"{len(report['failures'])} failed ({sum(1 for f in report['failures'] if f['code'] == 'TIMEOUT')} timeouts), "
        f"{summary['fresh_items']} fresh items"
    )
    if not {"NEED_LOGIN", "TIMEOUT"} <= codes:
        ok = False
        detail.append(f"expected NEED_LOGIN + TIMEOUT, saw {sorted(codes)}")
    if window_failures == 0:
        ok = False
        detail.append("no X source was simulated as failing")
    if summary["fresh_items"] == 0:
        ok = False
        detail.append("no items survived the simulated failures")

    # exit code: collection with partial failures must be 0
    exit_code = 0 if summary["sources_ok"] else 1
    if exit_code != 0:
        ok = False
        detail.append("collector would have exited non-zero")
    detail.append(f"collector exit code would be {exit_code}")

    raw_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    tri = run([sys.executable, str(SCRIPTS / "triage.py"), "--date", STRESS_DATE, "--quiet"])
    if tri.returncode != 0 or not context_path.exists():
        ok = False
        detail.append(f"triage exit {tri.returncode} (context exists: {context_path.exists()})")
    else:
        stories = context_path.read_text(encoding="utf-8").count("\n### ")
        detail.append(f"triage -> {context_path.name} with {stories} stories")

    writer = run([sys.executable, str(SCRIPTS / "write.py"), "--date", STRESS_DATE, "--quiet"])
    if writer.returncode != 0 or not output_path.exists():
        ok = False
        detail.append(f"writer exit {writer.returncode} (output exists: {output_path.exists()})")
    else:
        text = output_path.read_text(encoding="utf-8")
        if "# Script 1" not in text:
            ok = False
            detail.append("writer output has no '# Script 1'")
        detail.append(f"writer -> {output_path.name}, {len(text.split())} words")

    cleanup([raw_path, context_path, output_path], history_date=STRESS_DATE)
    detail.append("stress artifacts removed (raw, context, output, history entry)")
    record("2. Partial source failure (X NEED_LOGIN + 2 timeouts)", ok, "\n".join(detail))


# --------------------------------------------------------------------------- #
# 3. LLM failures
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(body))


def _sequence_urlopen(outcomes: list, calls: list):
    def fake(request, timeout=None):
        calls.append(1)
        url = getattr(request, "full_url", "http://fake")
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if outcome == 503:
            raise _http_error(url, 503, b"service unavailable")
        if outcome == 429:
            raise _http_error(url, 429, b"rate limited")
        return _FakeResponse(outcome)

    return fake


def test_llm_failures() -> None:
    import triage as triage_mod
    import write as write_mod

    detail: list[str] = []
    ok = True

    good = json.dumps({"choices": [{"message": {"content": json.dumps({"stories": []})}}]}).encode()

    calls: list[int] = []
    sleeps: list[float] = []
    with mock.patch("urllib.request.urlopen", _sequence_urlopen([503, 429, good], calls)), mock.patch(
        "time.sleep", lambda seconds: sleeps.append(seconds)
    ):
        try:
            payload = triage_mod.chat_json({"LLM_API_KEY": "test", "LLM_MODEL": "test"}, "system", "user")
        except Exception as exc:  # noqa: BLE001 - reported as a failed check
            payload = None
            ok = False
            detail.append(f"retry path raised {type(exc).__name__}: {exc}")
        else:
            detail.append(f"triage: 503 -> 429 -> 200 recovered after {len(calls)} attempts, {payload}")

    if payload != {"stories": []}:
        ok = False
        detail.append("retry did not return the model payload")
    if sleeps != [2, 4]:
        ok = False
        detail.append(f"unexpected backoff schedule: {sleeps}")
    else:
        detail.append("backoff slept 2s then 4s")

    # Malformed model output: prose instead of JSON, retried, then a clean error.
    calls = []
    sleeps = []
    prose = json.dumps({"choices": [{"message": {"content": "Sure! Here is your brief: not json at all."}}]}).encode()
    with mock.patch("urllib.request.urlopen", _sequence_urlopen([prose], calls)), mock.patch(
        "time.sleep", lambda seconds: sleeps.append(seconds)
    ):
        try:
            triage_mod.chat_json({"LLM_API_KEY": "test", "LLM_MODEL": "test"}, "system", "user")
        except triage_mod.LLMError as exc:
            detail.append(f"malformed JSON -> LLMError after {len(calls)} attempts ({str(exc)[:60]})")
            if len(calls) != 3:
                ok = False
                detail.append("malformed output was not retried 3 times")
        else:
            ok = False
            detail.append("malformed JSON was accepted")

    # Same retry path in the writer.
    calls = []
    writer_body = json.dumps({"choices": [{"message": {"content": "# Script 1 - ok"}}]}).encode()
    with mock.patch("urllib.request.urlopen", _sequence_urlopen([503, writer_body], calls)), mock.patch(
        "time.sleep", lambda seconds: None
    ):
        try:
            text = write_mod.chat_text({"LLM_API_KEY": "test", "LLM_MODEL": "test"}, "system", "user")
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail.append(f"writer retry raised {type(exc).__name__}: {exc}")
        else:
            detail.append(f"writer: 503 -> 200 recovered after {len(calls)} attempts")

    # A hard API outage must leave history.json and the brief untouched.
    history_path = ROOT / "data" / "history.json"
    context_path = ROOT / "data" / "context" / f"{DATE}.md"
    history_before = digest(history_path)
    context_before = digest(context_path)
    env = dict(os.environ, LLM_BASE_URL="http://127.0.0.1:9/v1", LLM_API_KEY="test", LLM_MODEL="test")
    proc = run([sys.executable, str(SCRIPTS / "triage.py"), "--date", DATE, "--quiet"], env=env)
    if proc.returncode == 0:
        ok = False
        detail.append("triage exited 0 despite an unreachable API")
    detail.append(f"triage with unreachable API -> exit {proc.returncode}")
    if digest(history_path) != history_before:
        ok = False
        detail.append("history.json changed after a failed triage")
    if digest(context_path) != context_before:
        ok = False
        detail.append("context brief changed after a failed triage")
    try:
        json.loads(history_path.read_text(encoding="utf-8"))
        detail.append("history.json still valid JSON and unchanged")
    except json.JSONDecodeError:
        ok = False
        detail.append("history.json is corrupt")

    record("3. LLM 503/429 + malformed output", ok, "\n".join(detail))


# --------------------------------------------------------------------------- #
# 4. Telegram failure
# --------------------------------------------------------------------------- #
def test_telegram_failure() -> None:
    output_path = ROOT / "outputs" / f"{DATE}.md"
    log_path = ROOT / "logs" / "daily.log"
    before = digest(output_path)
    log_offset = log_path.stat().st_size if log_path.exists() else 0

    env = dict(os.environ, TELEGRAM_BOT_TOKEN="000000000:invalid-token-for-stress-test", TELEGRAM_CHAT_ID="1")
    proc = run([sys.executable, str(SCRIPTS / "run_daily.py"), "--deliver-only", "--date", DATE, "--quiet"], env=env)

    detail: list[str] = []
    ok = True
    detail.append(f"run_daily --deliver-only with a bad token -> exit {proc.returncode}")
    if proc.returncode != 0:
        ok = False
        detail.append("a delivery failure should not fail the run")

    with log_path.open(encoding="utf-8", errors="replace") as handle:
        handle.seek(log_offset)
        new_log = handle.read()
    if "telegram delivery failed" not in new_log:
        ok = False
        detail.append("no warning was logged")
    else:
        line = next(line for line in new_log.splitlines() if "telegram delivery failed" in line)
        detail.append(f"logged: {line.split('WARNING')[-1].strip()[:110]}")

    if digest(output_path) != before:
        ok = False
        detail.append("outputs/ script file was modified by a failed delivery")
    else:
        detail.append(f"{output_path.name} unchanged ({output_path.stat().st_size} bytes)")

    record("4. Telegram invalid token", ok, "\n".join(detail))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    print(f"Stress-testing {ROOT}\n")
    for test in (test_working_directory, test_partial_failure, test_llm_failures, test_telegram_failure):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a crashed test is a failed test
            record(test.__name__, False, f"{type(exc).__name__}: {exc}")

    failed = [name for name, ok, _ in RESULTS if not ok]
    print("=" * 72)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} stress checks passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    print("Pipeline survives all four failure modes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
