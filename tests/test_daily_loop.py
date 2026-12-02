"""scripts/daily_local_loop.sh, run for real against stub commands in a throwaway tree.

The loop is launchd-only and always exits 0, so a broken gate shows up as a quiet log line. On
2026-11-01 ollama lost its models: step 1 died in 6 s, step 2 hung for 1,504 s and then reported
success with 0 episodes, and nobody was told. Since 2026-11-26 the LLM steps run on the free cloud
seats; exit 75 means "daily budget reached". Since 2026-12-01 the preflight is one real call per seat
(`ingest.cloud_llm --preflight`, which also heals a vanished model id) and seat alerts reach Roy.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def sandbox(tmp_path):
    def run(cli_ok: bool, failing: str = "", rc: int = 3, preflight_rc: int = 0,
            alert: str = "") -> tuple[list[str], list[str], str, list[str]]:
        repo = tmp_path / "repo"
        home = tmp_path / "home"
        (repo / "scripts").mkdir(parents=True)
        home.mkdir()
        shutil.copy(ROOT / "scripts" / "daily_local_loop.sh", repo / "scripts")
        calls = tmp_path / "calls.log"
        tasks = tmp_path / "tasks.log"
        envs = tmp_path / "env.log"
        _stub(repo / ".venv" / "bin" / "python", f"""
echo "$2 backend=$AEP_LLM_BACKEND cap=$AEP_LLM_RUN_CAP claude=${{AEP_ALLOW_CLAUDE_QUOTA:-}}" >> "{envs}"
case "$1" in
  -m) case "$3" in --preflight|--alerts) sfx=" $3" ;; *) sfx="" ;; esac; echo "$2$sfx" >> "{calls}"; case "$2" in *{failing or "__none__"}*) exit {rc} ;; esac ;;
esac
[ "$3" = "--preflight" ] && exit {preflight_rc}
[ "$3" = "--alerts" ] && printf '%s' "{alert}"
exit 0""")
        _stub(repo / "scripts" / "ko_quality_pass.sh", f'echo "ko_quality_pass $*" >> "{calls}"')
        _stub(repo / "scripts" / "ko_retry_residual.sh", f'echo "ko_retry_residual" >> "{calls}"')
        _stub(home / ".local" / "bin" / "td-task", f'echo "$*" >> "{tasks}"')
        _stub(home / ".local" / "bin" / "ccsecret", "exit 1")
        _stub(home / ".local" / "bin" / "roy-kakao", f'echo "kakao $* $(cat)" >> "{tasks}"')
        if cli_ok:
            _stub(home / ".local" / "bin" / "gemini-ask", "exit 0")
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "AEP_ALLOW_CLAUDE_QUOTA": "1"}
        r = subprocess.run(["bash", str(repo / "scripts" / "daily_local_loop.sh")], env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr     # launchd contract: the loop always exits 0
        read = lambda p: p.read_text(encoding="utf-8").splitlines() if p.exists() else []  # noqa: E731
        return read(calls), read(tasks), r.stdout, read(envs)

    return run


def test_all_steps_run_in_order_on_the_cloud_seats(sandbox):
    calls, tasks, _, _ = sandbox(cli_ok=True)
    assert calls[0] == "scripts.storage_guard"
    assert calls[1] == "ingest.cloud_llm --preflight"   # one real call per seat, heals model ids
    assert calls[2:4] == ["scripts.resegment_llm", "ingest.extract_vocab"]
    assert calls[4].startswith("ko_quality_pass ")
    assert calls[5] == "ko_retry_residual"      # daily retry of still-missing sentences, after ③
    assert calls[6] == "ingest.cloud_llm"       # today's seat spend goes into the log
    assert calls[7] == "ingest.cloud_llm --alerts"
    assert tasks == []


def test_steps_run_on_cloud_with_a_cap_and_never_on_claude_quota(sandbox):
    _, _, _, envs = sandbox(cli_ok=True)
    reseg = next(e for e in envs if e.startswith("scripts.resegment_llm"))
    vocab = next(e for e in envs if e.startswith("ingest.extract_vocab"))
    assert "backend=cloud cap=50 claude=" in reseg and reseg.endswith("claude=")
    assert "backend=cloud cap=10" in vocab
    assert not any("ollama" in e for e in envs)


def test_translation_defaults_to_two_shards(sandbox):
    calls, _, _, _ = sandbox(cli_ok=True)
    assert calls[4] == "ko_quality_pass 50 2"


def test_missing_worker_cli_skips_llm_steps_and_files_one_task(sandbox):
    calls, tasks, out, _ = sandbox(cli_ok=False)
    assert calls == ["scripts.storage_guard", "ingest.cloud_llm",
                     "ingest.cloud_llm --alerts"]   # guard needs no LLM; no preflight without a CLI
    assert len(tasks) == 1
    assert "[llm-seats]" in tasks[0] and "-P aep-review" in tasks[0]
    assert "건너뜀" in out


def test_a_failed_step_does_not_stop_the_next_and_is_reported(sandbox):
    calls, tasks, _, _ = sandbox(cli_ok=True, failing="extract_vocab")
    assert calls[-4].startswith("ko_quality_pass ") and calls[-3] == "ko_retry_residual"
    assert len(tasks) == 1 and "vocab" in tasks[0]


def test_budget_exit_75_is_not_a_failure(sandbox):
    calls, tasks, out, _ = sandbox(cli_ok=True, failing="resegment_llm", rc=75)
    assert "ko_retry_residual" in calls          # later steps still run
    assert tasks == []                           # the throttle working is not a td-task
    assert "budget reached" in out


def test_loop_never_mentions_an_ollama_preflight():
    src = (ROOT / "scripts" / "daily_local_loop.sh").read_text(encoding="utf-8")
    assert "ollama_client" not in src and "AEP_LLM_BACKEND=ollama run_step" not in src


def test_stub_env_does_not_leak_real_home():
    # Guards the fixture itself: the script must take its log path from $HOME.
    assert 'LOG="$HOME/Library/Logs/aep-daily-loop.log"' in (
        ROOT / "scripts" / "daily_local_loop.sh").read_text(encoding="utf-8")
    assert os.environ.get("HOME")


def test_no_seat_answering_the_preflight_skips_llm_steps_and_reports(sandbox):
    calls, tasks, out, _ = sandbox(cli_ok=True, preflight_rc=3)
    assert not any(c.startswith(("scripts.resegment_llm", "ko_quality_pass")) for c in calls)
    assert any("[llm-seats]" in t for t in tasks)
    assert "건너뜀" in out


def test_seat_alerts_reach_roy_by_kakao_and_the_dashboard(sandbox):
    alert = "agy-gemini: model gemini-x is gone; switched to gemini-y automatically"
    _, tasks, out, _ = sandbox(cli_ok=True, alert=alert)
    assert any(t.startswith("add aep-daily-loop: LLM seat alert") and alert in t for t in tasks)
    sent = "\n".join(tasks)
    assert "kakao send" in sent and sent.index(alert, sent.index("kakao send")) > 0
    assert alert in out
