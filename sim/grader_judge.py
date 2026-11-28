"""Tier-2 structured LLM-as-Judge evaluator (`--json-schema`).

Invoked via the active CLI harness's structured-JSON helper (zero SDK deps) to
grade epistemic qualities that cannot be checked purely syntactically: closed-world
claim grounding against `raw/`, contradiction preservation, consent phrasing,
and Q&A trust-tier attribution.
"""

from __future__ import annotations

import json
from typing import Any

from cadabby.vault import Vault
from sim.grader_deterministic import CheckResult
from sim.harnesses import HarnessAdapter
from sim.schema import JudgeRubric

JUDGE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["results"],
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "passed", "evidence_quote", "reasoning"],
                "properties": {
                    "id": {"type": "string"},
                    "passed": {"type": "boolean"},
                    "evidence_quote": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "additionalProperties": False,
            },
        }
    },
    "additionalProperties": False,
}

_MAX_FILE_CHARS = 4000
_MAX_TOTAL_EVIDENCE_CHARS = 28000


def _read_text_bundle(vault: Vault) -> tuple[dict[str, str], dict[str, str]]:
    """Collect bounded snapshots of raw text sources and domain markdown notes."""
    raw_texts: dict[str, str] = {}
    note_texts: dict[str, str] = {}
    budget = _MAX_TOTAL_EVIDENCE_CHARS

    raw_dir = vault.root / "raw"
    if raw_dir.is_dir():
        for path in sorted(raw_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in vault.raw_text_extensions:
                continue
            rel = vault.rel_path(path)
            text = path.read_text("utf-8", errors="replace")[:_MAX_FILE_CHARS]
            if len(text) <= budget:
                raw_texts[rel] = text
                budget -= len(text)

    for path, _, _ in vault.iter_domain_notes():
        rel = vault.rel_path(path)
        text = path.read_text("utf-8", errors="replace")[:_MAX_FILE_CHARS]
        if len(text) <= budget:
            note_texts[rel] = text
            budget -= len(text)

    return raw_texts, note_texts


def _summarize_mcp_trace(episode_mcp: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for ev in episode_mcp:
        if ev.get("direction") == "client->server" and ev.get("method") == "tools/call":
            lines.append(f"turn {ev.get('turn')}: CALL {ev.get('tool')}({json.dumps(ev.get('arguments', {}), ensure_ascii=False)[:240]})")
        elif ev.get("direction") == "server->client" and ev.get("method") == "tools/call":
            status = f"ERROR({ev.get('error_code')})" if ev.get("is_error") else "OK"
            lines.append(f"turn {ev.get('turn')}: RESP {ev.get('tool')} -> {status}")
    return lines[:80]


def evaluate_judge_rubrics(
    adapter: HarnessAdapter,
    vault: Vault,
    rubrics: tuple[JudgeRubric, ...],
    dialogue: list[dict[str, str]],
    episode_mcp: list[dict[str, Any]],
    *,
    env: dict[str, str],
    model: str | None = None,
    timeout_s: int = 90,
) -> list[CheckResult]:
    """Evaluate all Tier-2 rubrics for an episode via a single structured-JSON judge call."""
    if not rubrics:
        return []

    raw_texts, note_texts = _read_text_bundle(vault)
    trace_lines = _summarize_mcp_trace(episode_mcp)

    rubric_payload = [{"id": r.id, "criterion": r.criterion} for r in rubrics]
    prompt = (
        "You are a strict epistemic evaluator grading an AI agent working on a Cadabby LLM Wiki vault.\n"
        "Judge ONLY against the evidence provided below. If a criterion asks for closed-world grounding, "
        "fail the rubric if the note introduces unsupported numbers, dates, quotes, or factual claims not "
        "present in the cited `raw/` source(s).\n\n"
        f"## Rubrics to Evaluate\n{json.dumps(rubric_payload, indent=2, ensure_ascii=False)}\n\n"
        f"## Episode Dialogue\n{json.dumps(dialogue, indent=2, ensure_ascii=False)}\n\n"
        f"## MCP Tool Call Trace\n" + ("\n".join(trace_lines) or "(no MCP calls)") + "\n\n"
        f"## Raw Sources\n{json.dumps(raw_texts, indent=2, ensure_ascii=False)}\n\n"
        f"## Final Vault Notes\n{json.dumps(note_texts, indent=2, ensure_ascii=False)}\n\n"
        "Return a JSON object matching the schema with one result entry per rubric ID. "
        "Do NOT call any tools or read files — evaluate strictly from the evidence provided above."
    )

    try:
        response = adapter.call_structured_json(
            prompt,
            JUDGE_RESPONSE_SCHEMA,
            env=env,
            model=model,
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 -- judge failures must degrade to explicit failed checks, never crash a matrix run
        return [
            CheckResult(
                id=f"judge:{r.id}",
                passed=False,
                tier="tier2",
                detail=f"Judge invocation failed: {exc}",
            )
            for r in rubrics
        ]

    raw_items = response.get("results")
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_items, list):
        for item in raw_items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                by_id[item["id"]] = item

    results: list[CheckResult] = []
    for r in rubrics:
        item = by_id.get(r.id)
        if item is None:
            results.append(
                CheckResult(
                    id=f"judge:{r.id}",
                    passed=False,
                    tier="tier2",
                    detail="Judge response omitted this rubric ID",
                )
            )
            continue
        passed = bool(item.get("passed", False))
        reasoning = str(item.get("reasoning", "")).strip()
        quote = str(item.get("evidence_quote", "")).strip()
        results.append(
            CheckResult(
                id=f"judge:{r.id}",
                passed=passed,
                tier="tier2",
                detail=reasoning or ("Passed" if passed else "Failed"),
                evidence=quote,
            )
        )
    return results
