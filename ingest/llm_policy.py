"""LLM backend policy: the single gate every automated LLM call goes through.

2026-11-26 (Roy, relayed by the chief session): automated paths no longer use local ollama. Its
llama-server held 6.5 GB and caused critical memory pressure on the 16 GB Mac mini. They use the free
subscription seats in ingest/cloud_llm.py (agy Claude, SuperGrok, agy Gemini) under daily call caps.
Claude Code's own weekly quota is still NOT used by automation (Roy, 2026-09-14; leaked twice).

- resolve(): AEP_LLM_BACKEND → "cloud" | "claude-cli".
             unset / "" / "auto" / "cloud" → cloud (free seats, capped).
             "ollama", "gemini", "vertex" are RETIRED: ValueError, so nothing can quietly bring the
             local model (or the closed Vertex billing account) back. Unknown values: ValueError.
- claude-cli: needs AEP_LLM_BACKEND=claude-cli AND AEP_ALLOW_CLAUDE_QUOTA=1. launchd/CI/the daily
             loop never set the latter (daily_local_loop.sh unsets it).
"""
from __future__ import annotations

import os

from ingest.cloud_llm import LLMBudgetExhausted  # re-exported: callers catch it from here

FREE_BACKENDS = ("cloud",)
RETIRED_BACKENDS = {
    "ollama": "local ollama was retired on 2026-11-26 (6.5 GB llama-server, RAM pressure)",
    "gemini": "Vertex billing closed 2026-10-17; Gemini now runs as a free agy seat under 'cloud'",
    "vertex": "Vertex billing closed 2026-10-17",
}


class ClaudeQuotaRefused(RuntimeError):
    pass


def claude_allowed() -> bool:
    return ((os.environ.get("AEP_LLM_BACKEND") or "").strip().lower() == "claude-cli"
            and os.environ.get("AEP_ALLOW_CLAUDE_QUOTA") == "1")


def require_claude_allowed() -> None:
    if not claude_allowed():
        raise ClaudeQuotaRefused(
            "claude -p refused: automated paths use the free cloud seats only. "
            "To spend the Claude Code subscription by hand set BOTH AEP_LLM_BACKEND=claude-cli "
            "and AEP_ALLOW_CLAUDE_QUOTA=1 (ingest/llm_policy.py).")


def resolve() -> str:
    c = (os.environ.get("AEP_LLM_BACKEND") or "cloud").strip().lower()
    if c in ("", "auto"):
        c = "cloud"           # never claude-cli by accident
    if c in RETIRED_BACKENDS:
        raise ValueError(f"AEP_LLM_BACKEND={c!r} is retired: {RETIRED_BACKENDS[c]}. Use cloud.")
    if c == "claude-cli":
        require_claude_allowed()
        return c
    if c not in FREE_BACKENDS:
        raise ValueError(f"unknown AEP_LLM_BACKEND={c!r}; use cloud")
    return c


def call_text(prompt: str, *, timeout_sec: int = 300, max_output_tokens: int = 8192,
              schema: dict | None = None) -> str:
    """Free-seat text call (the caller parses JSON). claude-cli never comes here: callers branch on
    resolve() first. max_output_tokens is kept for call-site compatibility; the seats size their own.
    Raises LLMBudgetExhausted when every seat is capped or out of quota today."""
    if resolve() == "claude-cli":
        raise RuntimeError("call_text does not drive claude-cli; branch on resolve() first")
    del max_output_tokens
    from ingest import cloud_llm
    return cloud_llm.call_text(prompt, timeout_sec=timeout_sec, schema=schema)


__all__ = ["ClaudeQuotaRefused", "LLMBudgetExhausted", "call_text", "claude_allowed",
           "require_claude_allowed", "resolve"]
