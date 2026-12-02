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
    "agy-claude": {"cmd": ["gemini-ask", "-j", "-m", "claude-sonnet-5-5-high"], "kind": "agy",
                   "family": [r"^claude-sonnet-[\d-]+-high$", r"^claude-sonnet-[\d-]+-medium$"]},
    "grok":       {"cmd": ["grok-ask", "-j"], "kind": "grok",
                   "family": [r"^grok-[\d.]+$"]},
    "agy-gemini": {"cmd": ["gemini-ask", "-j", "-m", "gemini-4-hydrogen-medium"], "kind": "agy",
                   "family": [r"^gemini-[\d.-]+-hydrogen-medium$", r"^gemini-[\d.-]+-neon-medium$",
                              r"^gemini-[\d.-]+-flash-high$",
                              r"^gemini-[\d.-]+-flash-medium$", r"^gemini-[\d.-]+-[a-z]+-medium$"]},
}
# Model-id rot (2026-12-01, Roy: "모델 이름때문에 계속 숨은상태에서 멈추고 번역이 안되는데 원천적으로 막아줘"):
# gemini-3.8-flash-high vanished from agy and every call failed while the loop looked healthy. So a seat
# names a FAMILY: when a CLI says the model id is unknown, the seat lists the live models (`agy models`,
# `grok models`), picks the newest id of its family, remembers it in llm-models.json (not reset daily)
# and retries. If nothing in the family is left, the seat closes for the day and an ALERT is recorded;
# the daily loop sends every alert to Roy (python -m ingest.cloud_llm --alerts). Nothing fails silently.
_MODEL_RE = re.compile(r"unknown model|not recognized as a known model|invalid model|couldn'?t set model"
                       r"|model[^\n]{0,40}not (found|supported)", re.I)
_DEAD_DAYS = 7          # a dead id is retried after a week, in case the CLI only hid it for a while
DAILY_CAP = {"agy-claude": 150, "grok": 80, "agy-gemini": 200}

_QUOTA_RE = re.compile(r"\b(402|429)\b|quota|exhausted|rate.?limit|usage balance|resets in", re.I)
_run_calls = 0


def _state_file() -> Path:
    base = os.environ.get("AEP_LLM_STATE") or os.path.expanduser(
        "~/Library/Application Support/aep-review/llm-budget.json")
    p = Path(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _models_file() -> Path:
    return _state_file().with_name("llm-models.json")


def _model_overrides() -> dict:
    try:
        return json.loads(_models_file().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


@contextmanager
def _locked_models():
    """Read-modify-write llm-models.json under its own lock (translation shards run concurrently)."""
    p = _models_file()
    with open(p.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = _model_overrides()
        yield d
        tmp = p.with_name(f"{p.stem}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(p)


def seat_cmd(seat: str) -> list[str]:
    """The seat's command with its current model id (a remembered replacement wins over the default)."""
    cmd = list(SEATS[seat]["cmd"])
    m = _model_overrides().get(seat)
    if m:
        if "-m" in cmd:
            cmd[cmd.index("-m") + 1] = m
        else:
            cmd += ["-m", m]
    return cmd


def current_model(seat: str) -> str | None:
    cmd = seat_cmd(seat)
    return cmd[cmd.index("-m") + 1] if "-m" in cmd else None


def list_models(kind: str) -> list[str]:
    """Live model ids from the CLI; [] when it cannot be read."""
    try:
        if kind == "agy":
            out = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=60).stdout
            return [ln.split("\t")[0].strip() for ln in out.splitlines() if "\t" in ln]
        out = subprocess.run(["grok", "models"], capture_output=True, text=True, timeout=60).stdout
        return [m.group(1) for m in re.finditer(r"^\s*[*-]\s+(\S+)", out, re.M)]
    except (OSError, subprocess.SubprocessError):
        return []


def _version_key(model: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", model)]


def pick_model(seat: str, available: list[str], exclude: set[str]) -> str | None:
    """Newest live id of the seat's family, by family preference order; None when none is left."""
    for pat in SEATS[seat]["family"]:
        hits = [m for m in available if re.match(pat, m) and m not in exclude]
        if hits:
            return max(hits, key=_version_key)
    return None


def _alert(msg: str) -> None:
    """Something a person must see (not a quota day). The daily loop forwards these to Roy."""
    msg = msg[:300]
    with _locked_state() as st:
        st.setdefault("alerts", [])
        if msg not in st["alerts"]:
            st["alerts"].append(msg)
    log.error("ALERT %s", msg)


def _failed_model(cmd: list[str], blob: str) -> str:
    """The id the failing call really used (not what the file says now: another shard may have healed)."""
    if "-m" in cmd:
        return cmd[cmd.index("-m") + 1]
    m = re.search(r"model ['\"]([\w.:-]+)['\"]", blob)
    return m.group(1) if m else "(CLI default)"


def _heal_model(seat: str, failed: str, blob: str) -> bool:
    """The CLI rejected the model id: switch to the newest live id of the family. True = retry."""
    with _locked_state() as st:                   # no model ran: the seat's daily cap is not spent
        st["calls"][seat] = max(0, st["calls"].get(seat, 0) - 1)
    available = list_models(SEATS[seat]["kind"])
    today = date.today()
    with _locked_models() as d:
        if d.get(seat) and d[seat] != failed and d[seat] not in d.get("_dead", {}).get(seat, {}):
            return True                           # another shard already healed this seat: just retry
        prev = d.setdefault("_dead", {}).get(seat)
        prev = prev if isinstance(prev, dict) else {}
        dead = {k: v for k, v in prev.items() if (today - date.fromisoformat(v)).days < _DEAD_DAYS}
        dead[failed] = today.isoformat()
        d["_dead"][seat] = dead
        new = pick_model(seat, available, set(dead))
        if new:
            d[seat] = new
    if new:
        _alert(f"{seat}: model {failed} is gone; switched to {new} automatically")
        return True
    _close(seat, f"MODEL: {failed} unknown and no live model of its family ({len(available)} listed)")
    _alert(f"{seat}: model {failed} unknown and no replacement found; seat closed. {blob.strip()[:150]}")
    return False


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


def _model_error(seat: str, proc) -> str:
    """The error text when the CLI refused the model id, else "". A successful answer is never read
    for these words: only a failed exit, or an agy envelope whose status is not SUCCESS."""
    if SEATS[seat]["kind"] == "agy" and proc.returncode == 0:
        try:
            env = json.loads(proc.stdout or "")
        except json.JSONDecodeError:
            return ""
        if not isinstance(env, dict) or str(env.get("status", "SUCCESS")).upper() == "SUCCESS":
            return ""
        text = f"{env.get('error') or ''} {env.get('response') or ''}"
    elif proc.returncode != 0:
        text = (proc.stderr or "") + "\n" + (proc.stdout or "")[:4000]
    else:
        return ""
    return text if _MODEL_RE.search(text) else ""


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
        cmd = seat_cmd(seat) + ["-T", str(timeout_sec),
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
        if proc.returncode != 0 and _QUOTA_RE.search(blob) and not _MODEL_RE.search(blob):
            _run_calls -= 1
            _close(seat, next((ln for ln in blob.splitlines() if _QUOTA_RE.search(ln)), "quota"))
            continue                              # next seat; this call did not produce work
        err = _model_error(seat, proc)
        if err:
            _run_calls -= 1                       # no model ran: give the run budget back
            _heal_model(seat, _failed_model(cmd, err), err)
            continue                              # same seat with the new id, or the next seat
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
        with _locked_state() as st:
            st.setdefault("ok", {})[seat] = st.get("ok", {}).get(seat, 0) + 1
        log.info("%s answered in %.1fs", seat, time.time() - t0)
        return text


def describe() -> str:
    return "free seats " + " > ".join(f"{s}(cap {daily_cap(s)}/day)" for s in seat_order())


def status() -> dict:
    with _locked_state() as st:
        return {"day": st["day"], "calls": dict(st["calls"]), "closed": dict(st["closed"]),
                "caps": {s: daily_cap(s) for s in SEATS}}


def preflight() -> list[str]:
    """One tiny call per seat in order: heals rotten model ids before the real work, and returns the
    seats that answered. Spends at most one call per seat."""
    ok = []
    os.environ.pop("AEP_LLM_RUN_CAP", None)       # a step's run cap must not hide a seat from the check
    for seat in seat_order():
        with _locked_state() as st:
            if st["closed"].get(seat):
                continue
        try:
            os.environ["AEP_LLM_SEATS"], saved = seat, os.environ.get("AEP_LLM_SEATS", "")
            if call_text("Reply with exactly: OK", timeout_sec=120).strip():
                ok.append(seat)
        except Exception as e:                     # noqa: BLE001 - recorded, never fatal
            if not isinstance(e, LLMBudgetExhausted):
                _alert(f"{seat}: preflight failed: {str(e)[:200]}")
        finally:
            os.environ["AEP_LLM_SEATS"] = saved
    if not ok:
        _alert("no free LLM seat answered the preflight; translation is not running today")
    return ok


def alerts() -> list[str]:
    """Alerts recorded today, plus a zero-answer day when calls were attempted."""
    with _locked_state() as st:
        out = list(st.get("alerts", []))
        if sum(st["calls"].values()) and not sum(st.get("ok", {}).values()):
            out.append(f"{sum(st['calls'].values())} LLM calls today and none answered "
                       f"(closed: {st['closed'] or 'none'})")
    return out


if __name__ == "__main__":  # python -m ingest.cloud_llm  → today's spend per seat
    import sys
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if "--preflight" in sys.argv:
        good = preflight()
        print("preflight ok:", ", ".join(good) or "NONE")
        sys.exit(0 if good else 3)
    if "--alerts" in sys.argv:
        print("\n".join(alerts()))
        sys.exit(0)
    print(describe())
    print(json.dumps(status() | {"models": {s: current_model(s) for s in SEATS}}, indent=1,
                     ensure_ascii=False))
