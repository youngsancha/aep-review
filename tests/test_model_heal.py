"""A seat whose model id vanished heals itself and says so (2026-12-01).

gemini-3.8-flash-high was dropped from agy and every Gemini call failed while the daily loop looked
healthy. cloud_llm now treats "unknown model" as its own failure: it lists the live models, switches to
the newest id of the seat's family, records an alert for Roy, and retries. No family member left →
the seat closes for the day with an alert. A translation that merely contains the words is not an error.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from ingest import cloud_llm

AGY_MODELS = "gemini-4-neon-medium\tGemini 4 Neon (Medium)\ngemini-4-hydrogen-medium\tH\n" \
             "gemini-5-hydrogen-medium\tH5\nclaude-sonnet-5-5-high\tS\n"
GROK_MODELS = "Available models:\n  * grok-4.7 (default)\n  - grok-4.7-build-fast\n  - grok-4.6\n"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for v in ("AEP_LLM_SEATS", "AEP_LLM_RUN_CAP"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("AEP_LLM_STATE", str(tmp_path / "budget.json"))
    monkeypatch.setattr(cloud_llm, "_run_calls", 0)


def _envelope(status, response="", error=""):
    return json.dumps({"status": status, "response": response, "error": error})


def _fake(monkeypatch, handler):
    calls = []

    def run(cmd, input=None, **kw):
        calls.append(cmd)
        rc, out, err = handler(cmd)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_vanished_agy_model_switches_to_newest_of_family_and_alerts(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")

    def handler(cmd):
        if cmd[:2] == ["agy", "models"]:
            return 0, AGY_MODELS, ""
        model = cmd[cmd.index("-m") + 1]
        if model == "gemini-4-hydrogen-medium":
            return 0, _envelope("ERROR", error=f"model {model} is not recognized as a known model"), ""
        return 0, _envelope("SUCCESS", "번역"), ""
    calls = _fake(monkeypatch, handler)
    assert cloud_llm.call_text("x") == "번역"
    assert cloud_llm.current_model("agy-gemini") == "gemini-5-hydrogen-medium"   # newest, same family
    assert any("switched to gemini-5-hydrogen-medium" in a for a in cloud_llm.alerts())
    assert cloud_llm.status()["calls"]["agy-gemini"] == 1      # the failed try was given back
    # remembered across calls: the dead id is not tried again
    calls.clear()
    cloud_llm.call_text("y")
    assert [c for c in calls if c[0] == "gemini-ask"][0][3] == "gemini-5-hydrogen-medium"


def test_grok_unknown_model_picks_live_grok_and_retries(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "grok")

    def handler(cmd):
        if cmd[:2] == ["grok", "models"]:
            return 0, GROK_MODELS, ""
        if "-m" not in cmd:
            return 2, "", "grok-ask: Couldn't set model 'grok-4.6': Invalid params: \"unknown model id\""
        return 0, "answer", ""
    _fake(monkeypatch, handler)
    assert cloud_llm.call_text("x") == "answer"
    assert cloud_llm.current_model("grok") == "grok-4.7"         # build-fast is not the plain family


def test_no_family_member_left_closes_the_seat_with_an_alert(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-claude,agy-gemini")

    def handler(cmd):
        if cmd[:2] == ["agy", "models"]:
            return 0, "gemini-4-hydrogen-medium\tH\n", ""
        if cmd[3].startswith("claude"):
            return 0, _envelope("ERROR", error="invalid model selection: not recognized as a known model"), ""
        return 0, _envelope("SUCCESS", "ok from gemini"), ""
    _fake(monkeypatch, handler)
    assert cloud_llm.call_text("x") == "ok from gemini"          # falls through to the next seat
    st = cloud_llm.status()
    assert st["closed"]["agy-claude"].startswith("MODEL:")
    assert any("agy-claude" in a and "seat closed" in a for a in cloud_llm.alerts())


def test_a_translation_mentioning_unknown_model_is_not_an_error(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")
    text = "That is an unknown model of car."
    _fake(monkeypatch, lambda cmd: (0, _envelope("SUCCESS", text), ""))
    assert cloud_llm.call_text("x") == text
    assert cloud_llm.alerts() == []


def test_a_day_of_calls_with_zero_answers_is_an_alert(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")
    _fake(monkeypatch, lambda cmd: (1, "", "boom"))
    with pytest.raises(RuntimeError):
        cloud_llm.call_text("x")
    assert any("none answered" in a for a in cloud_llm.alerts())


def test_two_dead_ids_never_ping_pong(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")
    listed = "gemini-4-hydrogen-medium\tH\ngemini-5-hydrogen-medium\tH5\n"   # listed but both refuse

    def handler(cmd):
        if cmd[:2] == ["agy", "models"]:
            return 0, listed, ""
        return 0, _envelope("ERROR", error="model not recognized as a known model"), ""
    calls = _fake(monkeypatch, handler)
    with pytest.raises(cloud_llm.LLMBudgetExhausted):
        cloud_llm.call_text("x")
    assert len([c for c in calls if c[0] == "gemini-ask"]) == 2   # each id tried once, then closed
    assert cloud_llm.status()["closed"]["agy-gemini"].startswith("MODEL:")


def test_a_shard_that_failed_on_the_old_id_does_not_kill_the_healed_one(monkeypatch):
    """Concurrent shards: shard 1 healed to neon; shard 2's call on the OLD id fails afterwards."""
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")
    with cloud_llm._locked_models() as d:          # shard 1 already healed
        d["agy-gemini"] = "gemini-4-neon-medium"
        d["_dead"] = {"agy-gemini": {"gemini-4-hydrogen-medium": "2026-12-01"}}
    assert cloud_llm._heal_model("agy-gemini", "gemini-4-hydrogen-medium", "unknown model") is True
    assert cloud_llm.current_model("agy-gemini") == "gemini-4-neon-medium"
    assert "agy-gemini" not in cloud_llm.status()["closed"]


def test_a_quota_refusal_that_names_the_model_is_quota_not_a_dead_id(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "agy-gemini")
    _fake(monkeypatch, lambda cmd: (1, "", "429: model gemini-4-hydrogen-medium is not available, "
                                          "quota exhausted"))
    with pytest.raises(cloud_llm.LLMBudgetExhausted):
        cloud_llm.call_text("x")
    assert not cloud_llm._model_overrides()                  # nothing marked dead, nothing switched
    assert not cloud_llm.status()["closed"]["agy-gemini"].startswith("MODEL:")


def test_a_grok_answer_quoting_an_error_payload_is_a_good_answer(monkeypatch):
    monkeypatch.setenv("AEP_LLM_SEATS", "grok")
    text = '{"status": "ERROR", "detail": "invalid model"} is what the API printed.'
    _fake(monkeypatch, lambda cmd: (0, text, ""))
    assert cloud_llm.call_text("x") == text
    assert cloud_llm.alerts() == []
