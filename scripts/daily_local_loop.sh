#!/usr/bin/env bash
# aep-review 로컬 일일 루프 — Claude 토큰 0. LaunchAgent com.roy.aep-daily-loop 가 매일 16:30(로컬) 호출.
#
# CI 가 끝난 뒤에 돈다: aep-sync(16:00Z, RSS→STT→R2 호스팅) · aep-r2-upload(17:00Z + ≤300분, 백카탈로그
# 재STT). 그 결과물 위에서 세 단계를 순서대로:
#   ⓪ storage guard      scripts/storage_guard   — drains retired Storage buckets (tts) and files a td-task
#                        when Storage nears the 1 GB free cap (restricted 2026-10-11 at 1.25 GB).
#   ① 문장 경계 재점검  scripts/resegment_llm   — 규칙 분절의 14단어/9초 컷을 뜻 기준으로.
#   ② vocab 추출        ingest/extract_vocab    — CI 는 --no-vocab 이라 여기 말고는 아무도 안 한다.
#   ③ 한국어 번역       scripts/ko_quality_pass — A 백필(없는 문장) → B 재검수(직역→뉘앙스).
#   ④ 남은 문장 재시도  scripts/ko_retry_residual
# ⛔ 순서가 곧 정합성이다. 번역 키(trKey)는 문장 텍스트라 ①이 경계를 바꾼 문장만 키가 새로 생긴다 —
#    ①을 ③ 뒤에 돌리면 방금 번역한 문장이 그날 바로 키를 잃는다. 재STT 된 회차도 segments 가 통째로
#    새로 와서 ①의 표식(sent:true)이 사라지므로 다음날 ①이 다시 잡는다(멱등).
#
# LLM backend (2026-11-26, Roy via the chief session): the FREE cloud seats in ingest/cloud_llm.py
# (agy Claude, SuperGrok, agy Gemini: subscription sign-ins, no paid key). Local ollama is retired: its
# llama-server held 6.5 GB and caused critical RAM pressure, and llm_policy now refuses
# AEP_LLM_BACKEND=ollama, so nothing here can start it again. Claude Code's own quota is never used.
#
# Budget: each seat has a daily call cap (shared counter, `python -m ingest.cloud_llm` shows it), and
# each step gets its own per-run cap below so step ① cannot starve ③. A step that hits its cap exits
# 75: that is the throttle working, not a failure, and tomorrow's run resumes (every step is idempotent).
#
# 각 단계는 실패해도 다음 단계로 넘어간다. 종료 코드는 항상 0 — 재시작은 KeepAlive 가 아니라 달력
# 스케줄이 한다(com.roy.aep-daily-loop, 16:30 local, RunAtLoad=false).
#
#   RESEG_NEWEST=60 RESEG_LIMIT=8 VOCAB_LIMIT=6 KO_PER_SHOW=50 bash scripts/daily_local_loop.sh
#   tail -f ~/Library/Logs/aep-daily-loop.log
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
CCSECRET="${CCSECRET:-$HOME/.local/bin/ccsecret}"
STATE="$HOME/Library/Application Support/aep-review"
LOG="$HOME/Library/Logs/aep-daily-loop.log"
LOCK="$STATE/daily-loop.lock"
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH
unset AEP_ALLOW_CLAUDE_QUOTA   # ⛔ 자동 경로에서 Claude Code 쿼터는 절대 안 쓴다 — ingest/llm_policy.py 의 이중 opt-in 관문
export AEP_LLM_BACKEND=cloud   # free subscription seats only (ingest/cloud_llm.py); ollama is retired
# Roy 2026-12-01: run on the Google AI Pro free credits only (gemini-ask seats); grok is left out.
export AEP_LLM_SEATS="${AEP_LLM_SEATS:-agy-gemini,agy-claude}"
RESEG_NEWEST="${RESEG_NEWEST:-60}"   # 쇼별 최신 N편을 훑는다 — 신규 + 최근 재STT 회차가 여기 들어온다
RESEG_LIMIT="${RESEG_LIMIT:-4}"      # episodes re-split per day (~9 calls each at the cloud chunk size)
VOCAB_LIMIT="${VOCAB_LIMIT:-6}"
KO_PER_SHOW="${KO_PER_SHOW:-50}"
KO_SHARDS="${KO_SHARDS:-2}"
# Per-process call caps (AEP_LLM_RUN_CAP). Worst case a day = 50 + 10 + 4x30 + 40 = 220 calls, under the
# seat caps (Gemini seats: agy-gemini 200 + agy-claude 150). The old ollama loop made ~11,000 calls a day.
RESEG_CALLS="${RESEG_CALLS:-50}"
VOCAB_CALLS="${VOCAB_CALLS:-10}"
KO_CALLS="${KO_CALLS:-30}"           # per process: 2 phases (A, B) x 2 shards = 4 processes
RETRY_CALLS="${RETRY_CALLS:-40}"
mkdir -p "$STATE" "$(dirname "$LOG")"
say() { echo "[$(date '+%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -f "$LOCK/pid" ] && kill -0 "$(cat "$LOCK/pid")" 2>/dev/null; then
    say "이미 실행 중(pid $(cat "$LOCK/pid")) — 종료"; exit 0
  fi
  say "죽은 락 정리 후 진행"; rm -rf "$LOCK"; mkdir "$LOCK" 2>/dev/null || exit 0
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT INT TERM
[ -x "$PY" ] || { say "missing venv at $PY"; exit 0; }
cd "$ROOT" || exit 0

# 자격증명: Supabase 는 Keychain(ccsecret). The LLM seats use the worker CLIs' own subscription sign-ins.
for v in SUPABASE_URL SUPABASE_SERVICE_KEY; do
  val="$("$CCSECRET" get aep-review "$v" 2>/dev/null || true)"
  [ -n "$val" ] && export "$v=$val"
done
if [ -f "$ROOT/.env.local" ]; then set -a; . "$ROOT/.env.local"; set +a; fi

FAILED=""
notify() {  # td-task 제목이 같으면 새로 만들지 않는다. 알림 실패가 루프를 멈추면 안 된다.
  command -v td-task >/dev/null 2>&1 && td-task add "$1" -P aep-review -p 1 -n "$2" >>"$LOG" 2>&1 || true
}

run_step() {  # run_step <이름> <명령...>
  local name="$1"; shift
  local t0; t0=$(date +%s)
  say "── $name 시작"
  "$@" >>"$LOG" 2>&1; local rc=$?
  if [ "$rc" -eq 0 ]; then say "── $name 끝 ($(( $(date +%s) - t0 ))s)"
  elif [ "$rc" -eq 75 ]; then say "── $name: free LLM budget reached ($(( $(date +%s) - t0 ))s) — resumes tomorrow"
  else say "── $name 실패 rc=$rc ($(( $(date +%s) - t0 ))s) — 다음 단계로"; FAILED="$FAILED [$name]"; fi
}

say "=== 일일 루프 시작 (reseg newest=$RESEG_NEWEST limit=$RESEG_LIMIT · vocab limit=$VOCAB_LIMIT · ko per-show=$KO_PER_SHOW) ==="
run_step "⓪ storage guard" "$PY" -m scripts.storage_guard
# Preflight: at least one worker CLI must be on PATH, or every LLM step would fail the same way.
# Seat preflight (2026-12-01): one tiny call per seat; a rotten model id is healed here, and when no
# seat answers the LLM steps are skipped and Roy is told (below) instead of failing quietly all day.
LLM_OK=0
if command -v gemini-ask >/dev/null 2>&1 || command -v grok-ask >/dev/null 2>&1; then
  "$PY" -m ingest.cloud_llm --preflight >>"$LOG" 2>&1 && LLM_OK=1
fi
if [ "$LLM_OK" -eq 1 ]; then
  AEP_LLM_RUN_CAP="$RESEG_CALLS" run_step "① 문장 경계" "$PY" -m scripts.resegment_llm --newest "$RESEG_NEWEST" --limit "$RESEG_LIMIT"
  AEP_LLM_RUN_CAP="$VOCAB_CALLS" run_step "② vocab"    "$PY" -m ingest.extract_vocab --limit "$VOCAB_LIMIT"
  AEP_LLM_RUN_CAP="$KO_CALLS"    run_step "③ 한국어 번역" bash "$ROOT/scripts/ko_quality_pass.sh" "$KO_PER_SHOW" "$KO_SHARDS"
  # ④ every episode: retry the sentences still missing (see the script)
  AEP_LLM_RUN_CAP="$RETRY_CALLS" run_step "④ 남은 문장 재시도" bash "$ROOT/scripts/ko_retry_residual.sh"
else
  say "no free LLM seat answered the preflight (or no worker CLI) — ①②③④ 건너뜀"
  FAILED="$FAILED [llm-seats]"
fi
"$PY" -m ingest.cloud_llm >>"$LOG" 2>&1 || true      # today's spend per seat, for the log
# Seat alerts: a model id that vanished, a seat that closed for a non-quota reason, a day with zero
# answers. These go to Roy directly (Kakao) as well as the dashboard, so a broken seat is never silent.
ALERTS="$("$PY" -m ingest.cloud_llm --alerts 2>>"$LOG" || true)"
if [ -n "$ALERTS" ]; then
  say "LLM seat alerts: $ALERTS"
  notify "aep-daily-loop: LLM seat alert" "$ALERTS"
  command -v roy-kakao >/dev/null 2>&1 && printf 'aep 번역 루프 LLM 좌석 알림\n%s\n' "$ALERTS" \
    | roy-kakao send --title "aep 번역 루프" --stdin >>"$LOG" 2>&1 || true
fi
if [ -n "$FAILED" ]; then
  notify "aep-daily-loop: step failed$FAILED" "Log: ~/Library/Logs/aep-daily-loop.log. If [llm-cli]: gemini-ask / grok-ask are missing from ~/.local/bin. A step that only hit its free LLM budget exits 75 and is not listed here. Seat spend: .venv/bin/python -m ingest.cloud_llm"
fi
say "=== 일일 루프 끝 ==="
exit 0
