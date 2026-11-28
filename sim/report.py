"""Scorecard aggregation (`pass@k`, `pass^k`), Markdown reporting, and run-to-run diffing."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from cadabby.fsutil import atomic_write
from sim.runner import TrialResult


def build_summary(run_id: str, results: list[TrialResult]) -> dict[str, Any]:
    """Aggregate trial results into per-(scenario, harness, model) reliability cells."""
    grouped: dict[tuple[str, str, str], list[TrialResult]] = defaultdict(list)
    for res in results:
        grouped[(res.scenario_id, res.harness, res.model or "default")].append(res)

    cells: list[dict[str, Any]] = []
    for (scenario_id, harness, model), group in sorted(grouped.items()):
        k = len(group)
        passed_n = sum(1 for r in group if r.passed)
        tier1_fails = sum(1 for r in group if not r.tier1_passed)
        tier2_fails = sum(1 for r in group if r.tier1_passed and not r.tier2_passed)
        avg_ms = int(sum(r.duration_ms for r in group) / k) if k else 0
        avg_mcp = round(
            sum(sum(int(ep.metrics.get("mcp_tool_calls", 0)) for ep in r.episodes) for r in group) / k,
            2,
        )
        failed_checks = sorted(
            {
                chk.id
                for r in group
                for ep in r.episodes
                for chk in ep.checks
                if not chk.passed
            }
        )
        cells.append(
            {
                "scenario_id": scenario_id,
                "topology": group[0].topology,
                "harness": harness,
                "model": model,
                "trials": k,
                "passed": passed_n,
                "pass_rate": round(passed_n / k, 4) if k else 0.0,
                "pass_at_k": passed_n >= 1,
                "pass_hat_k": passed_n == k and k > 0,
                "tier1_fails": tier1_fails,
                "tier2_fails": tier2_fails,
                "avg_duration_ms": avg_ms,
                "avg_mcp_calls": avg_mcp,
                "failed_checks": failed_checks,
            }
        )

    return {
        "run_id": run_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total_trials": len(results),
        "passed_trials": sum(1 for r in results if r.passed),
        "all_passed": bool(results) and all(r.passed for r in results),
        "cells": cells,
        "trials": [r.to_dict() for r in results],
    }


def render_report_markdown(summary: dict[str, Any]) -> str:
    """Render a human-readable Markdown scorecard and longitudinal trajectory report."""
    lines = [
        f"# Cadabby Simulation Report: `{summary['run_id']}`",
        "",
        f"- **Created:** {summary['created_at']}",
        f"- **Trials:** {summary['passed_trials']} / {summary['total_trials']} passed",
        "",
        "## Matrix Scorecard",
        "",
        "| Scenario | Topology | Harness | Model | Trials | Pass Rate | `pass@k` | `pass^k` | T1 Fails | T2 Fails | Avg MCP | Avg Time |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | :---: | :---: | ---: | ---: | ---: | ---: |",
    ]

    for c in summary.get("cells", []):
        p_at = "PASS" if c["pass_at_k"] else "FAIL"
        p_hat = "PASS" if c["pass_hat_k"] else "FAIL"
        sec = f"{c['avg_duration_ms'] / 1000:.1f}s"
        lines.append(
            f"| `{c['scenario_id']}` | `{c['topology']}` | `{c['harness']}` | `{c['model']}` | "
            f"{c['trials']} | {c['passed']}/{c['trials']} ({c['pass_rate']*100:.0f}%) | "
            f"{p_at} | {p_hat} | {c['tier1_fails']} | {c['tier2_fails']} | "
            f"{c['avg_mcp_calls']} | {sec} |"
        )

    # Failed check diagnostics.
    failure_lines: list[str] = []
    for trial in summary.get("trials", []):
        if trial.get("passed"):
            continue
        label = f"`{trial['scenario_id']}` ({trial['harness']}/{trial['model'] or 'default'} t{trial['trial_index']})"
        if trial.get("error"):
            failure_lines.append(f"- {label}: **ERROR** — {trial['error']}")
        for ep in trial.get("episodes", []):
            for chk in ep.get("checks", []):
                if not chk.get("passed"):
                    failure_lines.append(
                        f"- {label} / `{ep['episode_id']}` / `{chk['id']}` ({chk['tier']}): {chk['detail']}"
                    )

    if failure_lines:
        lines += ["", "## Failure Details", "", *failure_lines]

    # Longitudinal trajectories for multi-episode trials.
    long_trials = [t for t in summary.get("trials", []) if len(t.get("episodes", [])) > 1]
    if long_trials:
        lines += ["", "## Longitudinal Episode Trajectories", ""]
        for trial in long_trials:
            lines += [
                f"### `{trial['scenario_id']}` — `{trial['harness']}` / `{trial['model'] or 'default'}` (trial {trial['trial_index']})",
                "",
                "| Ep | Episode ID | Status | Notes | Human | Machine | Stale | Unver | Lint E/W | Unfiled | Debt A/H | MOCs | MCP |",
                "| ---: | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :---: | :---: | ---: |",
            ]
            for ep in trial["episodes"]:
                m = ep.get("metrics", {})
                tiers = m.get("trust_tiers", {})
                status = "PASS" if ep.get("passed") else "FAIL"
                lines.append(
                    f"| {ep['episode_index']} | `{ep['episode_id']}` | {status} | {m.get('notes_total', 0)} | "
                    f"{tiers.get('human-reviewed', 0)} | {tiers.get('machine-confirmed', 0)} | "
                    f"{tiers.get('stale-verified', 0)} | {tiers.get('unverified', 0)} | "
                    f"{m.get('lint_errors', 0)}/{m.get('lint_warnings', 0)} | {m.get('unfiled_notes', 0)} | "
                    f"{m.get('debt_agent_payable', 0)}/{m.get('debt_human_owed', 0)} | "
                    f"{m.get('moc_count', 0)} ({m.get('max_moc_links', 0)}) | {m.get('mcp_tool_calls', 0)} |"
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_run_artifacts(run_dir: Path, run_id: str, results: list[TrialResult]) -> dict[str, Any]:
    """Write `summary.json` and `report.md` into `run_dir`."""
    summary = build_summary(run_id, results)
    atomic_write(run_dir / "summary.json", json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    atomic_write(run_dir / "report.md", render_report_markdown(summary))
    return summary


def _load_summary(run_path: Path) -> dict[str, Any]:
    summary_file = run_path / "summary.json" if run_path.is_dir() else run_path
    if not summary_file.is_file():
        raise FileNotFoundError(f"Missing simulation summary: {summary_file}")
    data = json.loads(summary_file.read_text("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Malformed summary JSON: {summary_file}")
    return data


def compare_runs(run_a: Path, run_b: Path) -> dict[str, Any]:
    """Diff two simulation run directories (`baseline` vs `candidate`)."""
    sum_a = _load_summary(run_a)
    sum_b = _load_summary(run_b)

    cells_a = {(c["scenario_id"], c["harness"], c["model"]): c for c in sum_a.get("cells", [])}
    cells_b = {(c["scenario_id"], c["harness"], c["model"]): c for c in sum_b.get("cells", [])}
    all_keys = sorted(set(cells_a) | set(cells_b))

    rows: list[dict[str, Any]] = []
    regressions = 0
    improvements = 0

    for key in all_keys:
        ca = cells_a.get(key)
        cb = cells_b.get(key)
        scenario_id, harness, model = key
        rate_a = float(ca["pass_rate"]) if ca else None
        rate_b = float(cb["pass_rate"]) if cb else None
        hat_a = bool(ca["pass_hat_k"]) if ca else None
        hat_b = bool(cb["pass_hat_k"]) if cb else None
        fails_a = set(ca.get("failed_checks", [])) if ca else set()
        fails_b = set(cb.get("failed_checks", [])) if cb else set()
        mcp_delta = round(float(cb["avg_mcp_calls"]) - float(ca["avg_mcp_calls"]), 2) if (ca and cb) else None

        status = "unchanged"
        if rate_a is None:
            status = "added"
        elif rate_b is None:
            status = "removed"
        elif rate_b < rate_a or (hat_a and not hat_b):
            status = "regressed"
            regressions += 1
        elif rate_b > rate_a or (not hat_a and hat_b):
            status = "improved"
            improvements += 1

        rows.append(
            {
                "scenario_id": scenario_id,
                "harness": harness,
                "model": model,
                "status": status,
                "pass_rate_a": rate_a,
                "pass_rate_b": rate_b,
                "pass_hat_k_a": hat_a,
                "pass_hat_k_b": hat_b,
                "mcp_calls_delta": mcp_delta,
                "new_failures": sorted(fails_b - fails_a),
                "fixed_failures": sorted(fails_a - fails_b),
            }
        )

    return {
        "run_a": sum_a.get("run_id", str(run_a)),
        "run_b": sum_b.get("run_id", str(run_b)),
        "regressions": regressions,
        "improvements": improvements,
        "rows": rows,
    }


def format_comparison_markdown(diff: dict[str, Any]) -> str:
    """Render a side-by-side comparison table between two runs."""
    lines = [
        f"# Simulation Comparison: `{diff['run_a']}` -> `{diff['run_b']}`",
        "",
        f"- **Regressions:** {diff['regressions']}",
        f"- **Improvements:** {diff['improvements']}",
        "",
        "| Scenario | Harness | Model | Status | Pass Rate (A -> B) | `pass^k` (A -> B) | MCP Delta | New / Fixed Failures |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | ---: | :--- |",
    ]
    for row in diff["rows"]:
        ra = f"{row['pass_rate_a']*100:.0f}%" if row["pass_rate_a"] is not None else "—"
        rb = f"{row['pass_rate_b']*100:.0f}%" if row["pass_rate_b"] is not None else "—"
        ha = ("PASS" if row["pass_hat_k_a"] else "FAIL") if row["pass_hat_k_a"] is not None else "—"
        hb = ("PASS" if row["pass_hat_k_b"] else "FAIL") if row["pass_hat_k_b"] is not None else "—"
        delta = f"{row['mcp_calls_delta']:+.2f}" if row["mcp_calls_delta"] is not None else "—"
        notes: list[str] = []
        if row["new_failures"]:
            notes.append("NEW: " + ", ".join(row["new_failures"][:3]))
        if row["fixed_failures"]:
            notes.append("FIXED: " + ", ".join(row["fixed_failures"][:3]))
        lines.append(
            f"| `{row['scenario_id']}` | `{row['harness']}` | `{row['model']}` | **{row['status']}** | "
            f"{ra} -> {rb} | {ha} -> {hb} | {delta} | {'; '.join(notes) or '—'} |"
        )
    return "\n".join(lines).rstrip() + "\n"
