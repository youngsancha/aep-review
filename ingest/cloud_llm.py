"""Free cloud LLM seats for the automated paths: subscription quota only, never a paid key.

Why (Roy, 2026-11-26, relayed by the chief session): the local ollama llama-server held 6.5 GB and put
the 16 GB Mac mini under critical memory pressure. The daily loop now uses the free subscription
pools Roy already pays for, through the headless worker CLIs in ~/.local/bin:

  seat         CLI                                   pool billed                       measured 11-26
  agy-claude   gemini-ask -m claude-sonnet-5-5-high  Google AI Pro, agy "Claude and GPT"  5 s / call
  grok         grok-ask                              SuperGrok subscription session       402 when the week is spent
  agy-gemini   gemini-ask -m gemini-4-hydrogen-medium Google AI Pro, agy "Gemini Models"   8 s / call (12-01)

Neither wrapper takes an API key: agy runs on the Google AI Pro sign-in, grok on ~/.grok/auth.json
(oidc). Claude Code's own quota (`claude -p`) is NOT a seat here: it stays behind the double opt-in in
ingest/llm_policy.py (two leaks: 09-10 53.7% of a week, 09-13 6 pp).

⛔ Budget. These pools are shared with Roy's interactive work and the old loop made ~11,000 calls a
   day. Two caps:
   - per seat per local day: AEP_LLM_CAP_<SEAT> (defaults in DAILY_CAP), counted in a locked file that
     every process shares (the translation step runs shards in parallel);
   - per PROCESS: AEP_LLM_RUN_CAP, counted in memory. The daily loop sets one per step so step ① cannot
     starve ③; a step that spawns N processes can spend N x the cap (ko_quality_pass: 2 phases x shards).
   Only calls that reached a model count against the run cap; a quota refusal that falls through to
   the next seat does not.
   A seat that answers with a quota error (402/429/"quota"/"exhausted") is closed for the rest of the
   day. When every seat is capped or closed, LLMBudgetExhausted is raised: callers must STOP, not
   treat it as one failed batch (a half-done episode saved as "done" is never retried).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

log = logging.getLogger(__name__)


class LLMBudgetExhausted(RuntimeError):
    """Every free seat is capped or out of quota today. Stop the run; tomorrow resumes it."""


class _SeatQuota(RuntimeError):
    """A seat refused for quota reasons: close it for the day and try the next one."""


# Order = preference. agy-claude is fast and its pool sat at 0% on 11-26; grok is the second lineage;
# 2026-12-01: gemini-3.8-flash-high was dropped from agy; gemini-4-hydrogen-medium answers in ~8 s.
# The daily loop pins AEP_LLM_SEATS to the Gemini seat first (Roy: Google AI Pro free credits only).
SEATS: dict[str, dict] = {
    "agy-claude": {"cmd": ["gemini-ask", "-j", "-m", "claude-sonnet-5-5-high"], "kind": "agy"},
    "grok":       {"cmd": ["grok-ask", "-j"], "kind": "grok"},
    "agy-gemini": {"cmd": ["gemini-ask", "-j", "-m", "gemini-4-hydrogen-medium"], "kind": "agy"},
}
DAILY_CAP = {"agy-claude": 150, "grok": 80, "agy-gemini": 200}

_QUOTA_RE = re.compile(r"\b(402|429)\b|quota|exhausted|rate.?limit|usage balance|resets in", re.I)
_run_calls = 0


def _state_file() -> Path:
    base = os.environ.get("AEP_LLM_STATE") or os.path.expanduser(
        "~/Library/Application Support/aep-review/llm-budget.json")
    p = Path(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _locked_state():
    """Read-modify-write the shared counter under an exclusive lock (shards run concurrently)."""
    p = _state_file()
    with open(p.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            st = json.loads(p.read_text()) if p.exists() else {}
        except (OSError, json.JSONDecodeError):
            st = {}
        today = date.today().isoformat()          # local day: the loop runs at 16:30 local
        if st.get("day") != today:
            st = {"day": today, "calls": {}, "closed": {}}
        yield st
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(p)


def seat_order() -> list[str]:
    """AEP_LLM_SEATS=grok,agy-claude reorders or narrows the seats; unknown names are refused."""
    raw = os.environ.get("AEP_LLM_SEATS", "").strip()
    if not raw:
        return list(SEATS)
    names = [s.strip().lower() for s in raw.split(",") if s.strip()]
    bad = [n for n in names if n not in SEATS]
    if bad:
        raise ValueError(f"unknown AEP_LLM_SEATS {bad}; known: {list(SEATS)}")
    return names


def daily_cap(seat: str) -> int:
    v = os.environ.get("AEP_LLM_CAP_" + seat.upper().replace("-", "_"), "").strip()
    return int(v) if v.isdigit() else DAILY_CAP[seat]


def run_cap() -> int | None:
    v = os.environ.get("AEP_LLM_RUN_CAP", "").strip()
    return int(v) if v.isdigit() else None


def run_calls_left() -> int | None:
    """Calls this process may still make under AEP_LLM_RUN_CAP (None = no run cap)."""
    cap = run_cap()
    return None if cap is None else max(0, cap - _run_calls)


def _reserve() -> str:
    """Pick the first seat with budget left and count the call before it is made."""
    global _run_calls
    cap = run_cap()
    if cap is not None and _run_calls >= cap:
        raise LLMBudgetExhausted(f"run cap reached ({cap} calls, AEP_LLM_RUN_CAP)")
    with _locked_state() as st:
        for seat in seat_order():
            if st["closed"].get(seat):
                continue
            if st["calls"].get(seat, 0) >= daily_cap(seat):
                continue
            st["calls"][seat] = st["calls"].get(seat, 0) + 1
            _run_calls += 1
            return seat
        used = ", ".join(f"{s} {st['calls'].get(s, 0)}/{daily_cap(s)}"
                         + (" closed" if st["closed"].get(s) else "") for s in seat_order())
    raise LLMBudgetExhausted(f"every free seat is capped or out of quota today ({used})")


def _close(seat: str, why: str) -> None:
    with _locked_state() as st:
        st["closed"][seat] = why[:200]
    log.warning("seat %s closed for today: %s", seat, why[:200])


def _response_text(seat: str, stdout: str) -> str:
    """gemini-ask -j prints an envelope {"status", "response"}; grok-ask -j prints the answer."""
    if SEATS[seat]["kind"] == "agy":
        try:
            env = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout
        if isinstance(env, dict) and "response" in env:
            if str(env.get("status", "SUCCESS")).upper() != "SUCCESS":
                msg = f"{seat} status={env.get('status')}: {str(env)[:300]}"
                if _QUOTA_RE.search(msg):
                    raise _SeatQuota(msg)       # agy may exit 0 with a quota error in the envelope
                raise RuntimeError(msg)
            return str(env.get("response") or "")
    return stdout


def call_text(prompt: str, *, timeout_sec: int = 300, schema: dict | None = None) -> str:
    """Prompt → raw text (the caller parses JSON). Falls through seats on quota errors only.

    ⚠ Failures raise; an empty string would defeat the callers' consecutive-failure breakers.
    """
    if schema:
        prompt += ("\n\nReturn ONLY one JSON object, no prose, no code fence, matching this JSON Schema:\n"
                   + json.dumps(schema, ensure_ascii=False))
    global _run_calls
    while True:
        seat = _reserve()
        cmd = SEATS[seat]["cmd"] + ["-T", str(timeout_sec),
                                    "Follow the instructions in the text above exactly."]
        t0 = time.time()
        log.info("calling %s prompt_chars=%d", seat, len(prompt))
        try:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                                  encoding="utf-8", timeout=timeout_sec + 120)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"{seat} timed out after {timeout_sec + 120}s") from e
        except FileNotFoundError:
            _run_calls -= 1                       # nothing reached a model: give the run budget back
            _close(seat, f"{cmd[0]} not on PATH")
            continue
        # Only a FAILED call is read for quota words: a good translation may well contain "exhausted".
        # Measured 11-26: grok-ask exits 2 with "402 ... usage balance exhausted" on stderr.
        blob = (proc.stderr or "") + "\n" + (proc.stdout or "")[:2000]
        if proc.returncode != 0 and _QUOTA_RE.search(blob):
            _run_calls -= 1
            _close(seat, next((ln for ln in blob.splitlines() if _QUOTA_RE.search(ln)), "quota"))
            continue                              # next seat; this call did not produce work
        if proc.returncode != 0:
            raise RuntimeError(f"{seat} rc={proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
        try:
            text = _response_text(seat, proc.stdout or "")
        except _SeatQuota as e:
            _run_calls -= 1
            _close(seat, str(e))
            continue
        if not text.strip():
            raise RuntimeError(f"{seat} returned an empty response")
        log.info("%s answered in %.1fs", seat, time.time() - t0)
        return text


def describe() -> str:
    return "free seats " + " > ".join(f"{s}(cap {daily_cap(s)}/day)" for s in seat_order())


def status() -> dict:
    with _locked_state() as st:
        return {"day": st["day"], "calls": dict(st["calls"]), "closed": dict(st["closed"]),
                "caps": {s: daily_cap(s) for s in SEATS}}


if __name__ == "__main__":  # python -m ingest.cloud_llm  → today's spend per seat
    print(describe())
    print(json.dumps(status(), indent=1, ensure_ascii=False))
