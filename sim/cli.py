"""Command-line interface for `python3 -m sim`."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from sim.preflight import run_preflight
from sim.report import compare_runs, format_comparison_markdown, write_run_artifacts
from sim.runner import ForkSpec, MatrixRequest, TrialConfig, run_matrix, run_trial
from sim.schema import PackSpec, ScenarioSpec, ScenarioValidationError, default_scenarios_root, discover_scenarios


def _default_runs_dir() -> Path:
    return Path(__file__).resolve().parent.parent / ".sim-runs"


_CONTAMINATION_HELP = "Extra skill/plugin name to check for host-global installs (repeatable; scenario pack skills are added automatically)"


def _select_scenarios(
    scenarios_dir: Path | None,
    ids: list[str],
    tag: str | None,
) -> list[ScenarioSpec]:
    all_sc = discover_scenarios(scenarios_dir)
    if ids:
        by_id = {s.id: s for s in all_sc}
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise ScenarioValidationError(f"Unknown scenario id(s): {missing}; available: {sorted(by_id)}")
        selected = [by_id[i] for i in ids]
    else:
        selected = all_sc
    if tag:
        selected = [s for s in selected if tag in s.tags]
    return selected


def _pack_label(pack: PackSpec) -> str:
    return pack.skill_name or pack.path.name


def _contamination_skill_names(scenarios: list[ScenarioSpec], extra: list[str] | None) -> tuple[str, ...]:
    """Pack skill names from the selected scenarios plus any `--contamination-skill` flags."""
    names = [p.skill_name for s in scenarios for p in s.packs if p.skill_name]
    names.extend(extra or [])
    return tuple(dict.fromkeys(names))


def _cmd_list(args: argparse.Namespace) -> int:
    scenarios = _select_scenarios(Path(args.scenarios_dir) if args.scenarios_dir else None, [], args.tag)
    if args.json:
        payload = [
            {
                "id": s.id,
                "topology": s.topology,
                "episodes": len(s.episodes),
                "tags": list(s.tags),
                "packs": [_pack_label(p) for p in s.packs],
                "description": s.description,
            }
            for s in scenarios
        ]
        print(json.dumps(payload, indent=2))
        return 0

    for s in scenarios:
        ep_word = "episode" if len(s.episodes) == 1 else "episodes"
        tags_str = ", ".join(s.tags)
        packs_str = f" packs=[{', '.join(_pack_label(p) for p in s.packs)}]" if s.packs else ""
        print(f"{s.id:26s} [{s.topology:10s}] ({len(s.episodes)} {ep_word}) tags=[{tags_str}]{packs_str} -- {s.description}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    root = Path(args.scenarios_dir) if args.scenarios_dir else default_scenarios_root()
    try:
        scenarios = discover_scenarios(root)
    except ScenarioValidationError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 1

    print(f"Validated {len(scenarios)} scenario(s) under {root}: {[s.id for s in scenarios]}")
    if args.harnesses:
        harnesses = [h.strip() for h in args.harnesses.split(",") if h.strip()]
        report = run_preflight(harnesses, extra_skill_names=_contamination_skill_names(scenarios, args.contamination_skill))
        for name, bin_path in report.binaries.items():
            print(f"  harness {name}: {bin_path or 'MISSING'}")
        for finding in report.contaminations:
            print(f"  contamination [{finding.harness}] {finding.location}: {finding.detail}")
        if not report.is_ready(allow_global_contamination=args.allow_global_contamination):
            return 1
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    harnesses = tuple(h.strip() for h in args.harness.split(",") if h.strip())
    models = tuple(m.strip() for m in args.model.split(",") if m.strip()) if args.model else (None,)

    # Select first so scenario packs' skill names reach the contamination preflight.
    scenarios = _select_scenarios(Path(args.scenarios_dir) if args.scenarios_dir else None, args.scenarios, args.tag)
    if not scenarios:
        print("No scenarios matched the given filters.", file=sys.stderr)
        return 2

    report = run_preflight(harnesses, extra_skill_names=_contamination_skill_names(scenarios, args.contamination_skill))
    if report.missing_binaries:
        print(f"Missing harness binary on PATH: {report.missing_binaries}", file=sys.stderr)
        return 2
    if report.contaminations and not args.allow_global_contamination:
        print("Preflight refused run due to host-global Cadabby registrations:", file=sys.stderr)
        for c in report.contaminations:
            print(f"  - [{c.harness}] {c.location}: {c.detail}", file=sys.stderr)
        print("Uninstall global registrations or pass --allow-global-contamination to override.", file=sys.stderr)
        return 2

    run_id = args.run_id or time.strftime("run-%Y%m%d-%H%M%S", time.gmtime())
    output_root = Path(args.output_dir) if args.output_dir else _default_runs_dir()
    run_dir = (output_root / run_id).resolve()

    req = MatrixRequest(
        scenarios=tuple(scenarios),
        harnesses=harnesses,
        models=models,
        effort=args.effort,
        trials=args.trials,
        jobs=args.jobs,
        timeout_s=args.timeout,
        run_judge=not args.no_judge,
        always_judge=args.always_judge,
        sandbox=not args.no_sandbox,
        keep_vaults=args.keep_vaults,
    )
    results = run_matrix(req, run_dir)
    summary = write_run_artifacts(run_dir, run_id, results)
    print((run_dir / "report.md").read_text("utf-8"))
    print(f"Artifacts written to {run_dir}")
    return 0 if summary["all_passed"] else 1


def _resolve_trial_source(target: Path) -> tuple[Path, str]:
    """Resolve `(vault_dir, scenario_id)` from either a trial directory or a run directory."""
    trial_json = target / "trial_result.json"
    if trial_json.is_file():
        meta = json.loads(trial_json.read_text("utf-8"))
        vault_dir = target / "vault"
        if not vault_dir.is_dir():
            raise FileNotFoundError(f"Retained vault directory not found at {vault_dir}")
        return vault_dir, str(meta["scenario_id"])

    summary_json = target / "summary.json"
    if summary_json.is_file():
        summary = json.loads(summary_json.read_text("utf-8"))
        trials = summary.get("trials", [])
        retained = [t for t in trials if t.get("vault_retained")]
        if len(retained) == 1:
            t_dir = Path(retained[0]["trial_dir"])
            return t_dir / "vault", str(retained[0]["scenario_id"])
        raise ValueError(
            f"Run directory {target} has {len(retained)} retained trial vault(s); "
            "pass the specific `<run>/trials/<trial_dir>` path to `sim fork`."
        )
    raise FileNotFoundError(f"Expected a trial directory or run directory at {target}")


def _cmd_fork(args: argparse.Namespace) -> int:
    source_vault, scenario_id = _resolve_trial_source(Path(args.source).resolve())
    scenarios = _select_scenarios(Path(args.scenarios_dir) if args.scenarios_dir else None, [scenario_id], None)
    scenario = scenarios[0]

    report = run_preflight([args.harness], extra_skill_names=_contamination_skill_names([scenario], args.contamination_skill))
    if not report.is_ready(allow_global_contamination=args.allow_global_contamination):
        print("Preflight failed for fork run (missing binary or global contamination).", file=sys.stderr)
        return 2

    run_id = args.run_id or time.strftime(f"fork-{scenario_id}-ep{args.from_episode}-%Y%m%d-%H%M%S", time.gmtime())
    output_root = Path(args.output_dir) if args.output_dir else _default_runs_dir()
    run_dir = (output_root / run_id).resolve()

    cfg = TrialConfig(
        harness=args.harness,
        model=args.model,
        effort=args.effort,
        trial_index=1,
        timeout_s=args.timeout,
        run_judge=not args.no_judge,
        always_judge=args.always_judge,
        sandbox=not args.no_sandbox,
        keep_vault=True,
        refresh_shims=args.refresh_shims,
    )
    fork_spec = ForkSpec(
        source_vault=source_vault,
        from_episode=args.from_episode,
        refresh_shims=args.refresh_shims,
        refresh_packs=args.refresh_packs,
    )
    res = run_trial(scenario, cfg, run_dir / "trials" / f"{scenario.id}__{args.harness}__fork", fork_spec=fork_spec)
    summary = write_run_artifacts(run_dir, run_id, [res])
    print((run_dir / "report.md").read_text("utf-8"))
    print(f"Fork artifacts written to {run_dir}")
    return 0 if summary["all_passed"] else 1


def _cmd_compare(args: argparse.Namespace) -> int:
    diff = compare_runs(Path(args.run_a), Path(args.run_b))
    if args.json:
        print(json.dumps(diff, indent=2))
    else:
        print(format_comparison_markdown(diff))
    return 1 if diff["regressions"] > 0 else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m sim", description="Cadabby agent simulation framework")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List available simulation scenarios")
    p_list.add_argument("--tag", default=None)
    p_list.add_argument("--scenarios-dir", default=None)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_list)

    p_val = sub.add_parser("validate", help="Validate all scenario manifests and optional host preflight")
    p_val.add_argument("--scenarios-dir", default=None)
    p_val.add_argument("--harnesses", default=None, help="Comma-separated harnesses to preflight (e.g. agy,claude)")
    p_val.add_argument("--allow-global-contamination", action="store_true")
    p_val.add_argument("--contamination-skill", action="append", default=None, metavar="NAME", help=_CONTAMINATION_HELP)
    p_val.set_defaults(func=_cmd_validate)

    p_run = sub.add_parser("run", help="Run targeted or longitudinal simulation scenarios")
    p_run.add_argument("scenarios", nargs="*", help="Scenario IDs to run (default: all)")
    p_run.add_argument("--tag", default=None)
    p_run.add_argument("--scenarios-dir", default=None)
    p_run.add_argument("--harness", default="agy", help="Comma-separated harnesses (agy,claude)")
    p_run.add_argument("--model", default=None, help="Optional comma-separated model names")
    p_run.add_argument("--effort", default=None)
    p_run.add_argument("--trials", type=int, default=1)
    p_run.add_argument("--jobs", type=int, default=1)
    p_run.add_argument("--timeout", type=int, default=180)
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--output-dir", default=None)
    p_run.add_argument("--no-judge", action="store_true")
    p_run.add_argument("--always-judge", action="store_true")
    p_run.add_argument("--no-sandbox", action="store_true")
    p_run.add_argument("--keep-vaults", action="store_true")
    p_run.add_argument("--allow-global-contamination", action="store_true")
    p_run.add_argument("--contamination-skill", action="append", default=None, metavar="NAME", help=_CONTAMINATION_HELP)
    p_run.set_defaults(func=_cmd_run)

    p_fork = sub.add_parser("fork", help="Fork and replay a longitudinal run from an episode checkpoint")
    p_fork.add_argument("source", help="Path to a previous run directory or trial directory")
    p_fork.add_argument("--from-episode", type=int, required=True, help="1-based episode index to replay from")
    p_fork.add_argument("--harness", default="agy")
    p_fork.add_argument("--model", default=None)
    p_fork.add_argument("--effort", default=None)
    p_fork.add_argument("--timeout", type=int, default=180)
    p_fork.add_argument("--scenarios-dir", default=None)
    p_fork.add_argument("--output-dir", default=None)
    p_fork.add_argument("--run-id", default=None)
    p_fork.add_argument("--refresh-shims", action="store_true", help="Run cadabby install before replaying checkpoint")
    p_fork.add_argument(
        "--refresh-packs",
        action="store_true",
        help="Re-apply the scenario's packs with apply_pack.py --upgrade before replaying (e.g. after editing SKILL.md)",
    )
    p_fork.add_argument("--no-judge", action="store_true")
    p_fork.add_argument("--always-judge", action="store_true")
    p_fork.add_argument("--no-sandbox", action="store_true")
    p_fork.add_argument("--allow-global-contamination", action="store_true")
    p_fork.add_argument("--contamination-skill", action="append", default=None, metavar="NAME", help=_CONTAMINATION_HELP)
    p_fork.set_defaults(func=_cmd_fork)

    p_cmp = sub.add_parser("compare", help="Compare two simulation run directories side-by-side")
    p_cmp.add_argument("run_a", help="Baseline run directory (or summary.json)")
    p_cmp.add_argument("run_b", help="Candidate run directory (or summary.json)")
    p_cmp.add_argument("--json", action="store_true")
    p_cmp.set_defaults(func=_cmd_compare)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
