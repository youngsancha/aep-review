"""LLM backend contract — dispatch only, no real CLI or network call.

2026-11-26: local ollama retired (6.5 GB llama-server, RAM pressure). Automated paths use the free
cloud seats in ingest/cloud_llm.py under daily caps. Claude Code's quota stays behind a double opt-in.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from ingest import cloud_llm, extract_vocab
from ingest.llm_policy import LLMBudgetExhausted

PAYLOAD = {"vocab": [{"term": "boilerplate", "kind": "word"}]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for v in ("AEP_LLM_BACKEND", "AEP_ALLOW_CLAUDE_QUOTA", "AEP_LLM_SEATS", "AEP_LLM_RUN_CAP",
              "AEP_LLM_CAP_AGY_CLAUDE", "AEP_LLM_CAP_GROK", "AEP_LLM_CAP_AGY_GEMINI"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("AEP_LLM_STATE", str(tmp_path / "budget.json"))
    monkeypatch.setattr(cloud_llm, "_run_calls", 0)


def _stub_claude(monkeypatch, calls):
    def fake(prompt, timeout_sec=300):
        calls.append(("claude", prompt, timeout_sec))
        return PAYLOAD
    monkeypatch.setattr(extract_vocab, "call_claude", fake)


def _stub_cli(monkeypatch, calls, answers=None):
    """answers: seat -> (rc, stdout, stderr). Default: every seat answers PAYLOAD."""
    answers = answers or {}

    def fake_run(cmd, input=None, **kw):
        seat = next(s for s, d in cloud_llm.SEATS.items() if cmd[: len(d["cmd"])] == d["cmd"])
        calls.append((seat, input, cmd))
        rc, out, err = answers.get(seat, (0, None, ""))
        if out is None:
            body = json.dumps(PAYLOAD)
            out = json.dumps({"status": "SUCCESS", "response": body}) \
                if cloud_llm.SEATS[seat]["kind"] == "agy" else body
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    monkeypatch.setattr(subprocess, "run", fake_run)


def test_defaults_to_the_first_free_seat(monkeypatch):
    calls: list = []
    _stub_claude(monkeypatch, calls)
    _stub_cli(monkeypatch, calls)
    assert extract_vocab.call_llm("p") == PAYLOAD
    assert [c[0] for c in calls] == ["agy-claude"]
    assert "-m" in calls[0][2] and "claude-sonnet-5-5-high" in calls[0][2]


@pytest.mark.parametrize("value", ["ollama", " OLLAMA ", "gemini", "vertex"])
def test_retired_backends_are_refused_not_redirected(monkeypatch, value):
    """Nothing may quietly bring ollama (RAM) or Vertex (closed billing) back."""
    calls: list = []
    _stub_claude(monkeypatch, calls)
    _stub_cli(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_BACKEND", value)
    with pytest.raises(ValueError, match="retired"):
        extract_vocab.call_llm("p")
    assert calls == []


def test_unknown_backend_raises(monkeypatch):
    calls: list = []
    _stub_claude(monkeypatch, calls)
    _stub_cli(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_BACKEND", "gpt")
    with pytest.raises(ValueError):
        extract_vocab.call_llm("p")
    assert calls == []


@pytest.mark.parametrize("value", ["auto", "cloud", ""])
def test_auto_never_picks_claude_code_quota(monkeypatch, value):
    calls: list = []
    _stub_claude(monkeypatch, calls)
    _stub_cli(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_BACKEND", value)
    extract_vocab.call_llm("p")
    assert [c[0] for c in calls] == ["agy-claude"]


def test_claude_cli_refused_without_the_allow_flag(monkeypatch):
    from ingest.llm_policy import ClaudeQuotaRefused
    calls: list = []
    _stub_claude(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_BACKEND", "claude-cli")
    with pytest.raises(ClaudeQuotaRefused):
        extract_vocab.call_llm("p")
    assert calls == []


def test_claude_cli_with_double_optin(monkeypatch):
    calls: list = []
    _stub_claude(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_BACKEND", "claude-cli")
    monkeypatch.setenv("AEP_ALLOW_CLAUDE_QUOTA", "1")
    extract_vocab.call_llm("p")
    assert [c[0] for c in calls] == ["claude"]


def test_fenced_answer_goes_through_the_same_json_parser(monkeypatch):
    calls: list = []
    fenced = "```json\n" + json.dumps(PAYLOAD) + "\n```"
    _stub_cli(monkeypatch, calls, {"agy-claude": (0, json.dumps({"status": "SUCCESS", "response": fenced}), "")})
    assert extract_vocab.call_llm("p") == PAYLOAD


def test_quota_error_closes_the_seat_for_the_day_and_falls_through(monkeypatch):
    calls: list = []
    _stub_cli(monkeypatch, calls, {
        "agy-claude": (1, "", "Individual quota reached ... Resets in 151h"),
        "grok": (2, "", 'grok-ask: Internal error: {"message": "API error (status 402 Payment Required): '
                        'Grok Build usage balance exhausted"}'),
    })
    assert extract_vocab.call_llm("p") == PAYLOAD
    assert [c[0] for c in calls] == ["agy-claude", "grok", "agy-gemini"]
    calls.clear()
    extract_vocab.call_llm("p")                  # closed seats are not retried today
    assert [c[0] for c in calls] == ["agy-gemini"]
    st = cloud_llm.status()
    assert set(st["closed"]) == {"agy-claude", "grok"}


def test_a_good_answer_mentioning_exhausted_is_not_a_quota_error(monkeypatch):
    calls: list = []
    body = json.dumps({"vocab": [{"term": "exhausted", "kind": "word"}]})
    _stub_cli(monkeypatch, calls, {"agy-claude": (0, json.dumps({"status": "SUCCESS", "response": body}), "")})
    assert extract_vocab.call_llm("p")["vocab"][0]["term"] == "exhausted"
    assert cloud_llm.status()["closed"] == {}


def test_a_non_quota_failure_raises_without_closing_the_seat(monkeypatch):
    calls: list = []
    _stub_cli(monkeypatch, calls, {"agy-claude": (1, "", "network unreachable")})
    with pytest.raises(RuntimeError, match="agy-claude rc=1"):
        extract_vocab.call_llm("p")
    assert cloud_llm.status()["closed"] == {}


def test_daily_seat_caps_are_shared_and_exhaust_to_a_budget_error(monkeypatch):
    calls: list = []
    _stub_cli(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_CAP_AGY_CLAUDE", "2")
    monkeypatch.setenv("AEP_LLM_CAP_GROK", "1")
    monkeypatch.setenv("AEP_LLM_CAP_AGY_GEMINI", "0")
    for _ in range(3):
        extract_vocab.call_llm("p")
    assert [c[0] for c in calls] == ["agy-claude", "agy-claude", "grok"]
    with pytest.raises(LLMBudgetExhausted, match="capped"):
        extract_vocab.call_llm("p")
    assert len(calls) == 3                       # the refused call never reached a CLI


def test_run_cap_stops_one_process(monkeypatch):
    calls: list = []
    _stub_cli(monkeypatch, calls)
    monkeypatch.setenv("AEP_LLM_RUN_CAP", "1")
    extract_vocab.call_llm("p")
    with pytest.raises(LLMBudgetExhausted, match="run cap"):
        extract_vocab.call_llm("p")


def test_vocab_list_stops_on_budget_instead_of_skipping(monkeypatch):
    from ingest import store
    monkeypatch.setattr(store, "episodes_needing_vocab", lambda show=None: [{"id": 1}, {"id": 2}])
    seen = []

    def boom(ep, title=None, show=None):
        seen.append(ep)
        raise LLMBudgetExhausted("x")
    monkeypatch.setattr(extract_vocab, "extract_for_episode", boom)
    with pytest.raises(LLMBudgetExhausted):
        extract_vocab.extract_pending()
    assert seen == [1]


def test_seat_order_override_and_typos(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "grok, agy-claude")
    assert cloud_llm.seat_order() == ["grok", "agy-claude"]
    monkeypatch.setenv("AEP_LLM_SEATS", "groc")
    with pytest.raises(ValueError):
        cloud_llm.seat_order()


def test_no_seat_uses_a_paid_api_key():
    """The seats are the subscription worker CLIs; no seat may be a raw API client."""
    for d in cloud_llm.SEATS.values():
        assert d["cmd"][0] in ("gemini-ask", "grok-ask")
    src = (cloud_llm.__file__ and open(cloud_llm.__file__, encoding="utf-8").read())
    for key in ("XAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        assert key not in src


def test_no_vertex_client_module_remains():
    from pathlib import Path
    assert not (Path(extract_vocab.__file__).parent / "gemini_client.py").exists()


def test_quota_fallthrough_does_not_eat_the_run_cap(monkeypatch):
    """xcheck 11-26: with RUN_CAP=1 a quota refusal on seat 1 must still let seat 2 answer."""
    calls: list = []
    _stub_cli(monkeypatch, calls, {"agy-claude": (1, "", "429 quota reached")})
    monkeypatch.setenv("AEP_LLM_RUN_CAP", "1")
    assert extract_vocab.call_llm("p") == PAYLOAD
    assert [c[0] for c in calls] == ["agy-claude", "grok"]
    assert cloud_llm.run_calls_left() == 0


def test_agy_quota_inside_a_rc0_envelope_closes_the_seat(monkeypatch):
    calls: list = []
    env = json.dumps({"status": "ERROR", "response": "Individual quota reached. Resets in 151h"})
    _stub_cli(monkeypatch, calls, {"agy-claude": (0, env, "")})
    assert extract_vocab.call_llm("p") == PAYLOAD
    assert [c[0] for c in calls] == ["agy-claude", "grok"]
    assert "agy-claude" in cloud_llm.status()["closed"]


def test_resegment_never_starts_an_episode_it_cannot_finish():
    import inspect

    from scripts import resegment_llm as rl
    src = inspect.getsource(rl.resegment_episode)
    assert "run_calls_left" in src and "skipped" in src     # the pre-check exists
