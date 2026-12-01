"""Core episode runner, parallel matrix orchestrator, and checkpoint fork engine."""

from __future__ import annotations

import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cadabby.fsutil import atomic_write
from cadabby.vault import Vault
from sim.grader_deterministic import (
    CheckResult,
    TurnRecord,
    check_episode_protocol_invariants,
    check_turn_invariants,
    collect_episode_metrics,
    evaluate_assertion,
)
from sim.grader_judge import evaluate_judge_rubrics
from sim.harnesses import HarnessAdapter, get_harness_adapter
from sim.schema import EpisodeSpec, ScenarioSpec, UserAction
from sim.user_driver import apply_human_action, next_persona_action
from sim.workspace import TrialWorkspace


@dataclass(frozen=True)
class TrialConfig:
    """Execution parameters for one `(scenario, harness, model, trial_index)` job."""

    harness: str
    model: str | None = None
    effort: str | None = None
    trial_index: int = 1
    timeout_s: int = 180
    run_judge: bool = True
    always_judge: bool = False
    sandbox: bool = True
    keep_vault: bool = False
    refresh_shims: bool = False


@dataclass(frozen=True)
class EpisodeResult:
    """Graded outcome and telemetry for one episode."""

    episode_id: str
    episode_index: int
    passed: bool
    tier1_passed: bool
    tier2_passed: bool
    checks: tuple[CheckResult, ...]
    metrics: dict[str, Any]
    dialogue: tuple[dict[str, str], ...]
    git_tag: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "episode_index": self.episode_index,
            "passed": self.passed,
            "tier1_passed": self.tier1_passed,
            "tier2_passed": self.tier2_passed,
            "checks": [c.to_dict() for c in self.checks],
            "metrics": self.metrics,
            "dialogue": list(self.dialogue),
            "git_tag": self.git_tag,
        }


@dataclass(frozen=True)
class TrialResult:
    """Complete outcome of one simulation trial."""

    scenario_id: str
    topology: str
    harness: str
    model: str | None
    trial_index: int
    passed: bool
    tier1_passed: bool
    tier2_passed: bool
    duration_ms: int
    trial_dir: str
    vault_retained: bool
    episodes: tuple[EpisodeResult, ...] = ()
    error: str | None = None
    forked_from: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "topology": self.topology,
            "harness": self.harness,
            "model": self.model,
            "trial_index": self.trial_index,
            "passed": self.passed,
            "tier1_passed": self.tier1_passed,
            "tier2_passed": self.tier2_passed,
            "duration_ms": self.duration_ms,
            "trial_dir": self.trial_dir,
            "vault_retained": self.vault_retained,
            "episodes": [ep.to_dict() for ep in self.episodes],
            "error": self.error,
            "forked_from": self.forked_from,
        }


@dataclass(frozen=True)
class ForkSpec:
    """Checkpoint coordinates for replaying a scenario from `episode-<N>`."""

    source_vault: Path
    from_episode: int  # 1-based episode number to replay from (checks out episode-(N-1))
    refresh_shims: bool = False
    refresh_packs: bool = False  # re-apply scenario packs with --upgrade onto the checkpoint


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _run_agent_turn(
    adapter: HarnessAdapter,
    workspace: TrialWorkspace,
    scenario: ScenarioSpec,
    episode: EpisodeSpec,
    *,
    turn_num: int,
    prompt: str,
    session_id: str | None,
    config: TrialConfig,
    harness_events_path: Path,
) -> tuple[TurnRecord, str | None]:
    workspace.set_turn_context(episode.id, turn_num)
    before_hashes = workspace.file_hashes()
    before_mcp_len = len(workspace.read_mcp_trace())

    transcript = adapter.run_turn(
        prompt,
        session_id=session_id,
        cwd=workspace.vault_dir,
        env=workspace.harness_env(),
        model=config.model,
        effort=config.effort,
        timeout_s=config.timeout_s,
    )

    after_hashes = workspace.file_hashes()
    commit_sha = workspace.commit_all(
        f"agent: {episode.id} turn {turn_num}",
        as_human=False,
        tag=f"{episode.id}-turn-{turn_num}",
    )
    diff = workspace.diff_snapshots(before_hashes, after_hashes, commit_sha=commit_sha)
    all_mcp = workspace.read_mcp_trace()
    turn_mcp = tuple(all_mcp[before_mcp_len:])

    event_payload: dict[str, Any] = {
        "episode": episode.id,
        "turn": turn_num,
        "transcript": transcript.to_dict(),
        "diff": diff.to_dict(),
    }
    if transcript.returncode != 0 or not transcript.assistant_text:
        event_payload["raw_events_tail"] = list(transcript.raw_events[-10:])
    _append_jsonl(harness_events_path, event_payload)

    rec = TurnRecord(
        episode_id=episode.id,
        turn=turn_num,
        prompt=prompt,
        assistant_text=transcript.assistant_text,
        diff=diff,
        tool_calls=transcript.tool_calls,
        mcp_events=turn_mcp,
        before_hashes=before_hashes,
        after_hashes=after_hashes,
        duration_ms=transcript.duration_ms,
        returncode=transcript.returncode,
    )
    return rec, transcript.session_id


def _run_episode(
    scenario: ScenarioSpec,
    episode: EpisodeSpec,
    episode_idx: int,
    workspace: TrialWorkspace,
    adapter: HarnessAdapter,
    config: TrialConfig,
    harness_events_path: Path,
) -> EpisodeResult:
    pre_log: list[dict[str, Any]] = []
    for action in episode.pre_actions:
        pre_log.append(apply_human_action(workspace, scenario, action))

    session_id: str | None = None
    turn_num = 0
    episode_turns: list[TurnRecord] = []
    dialogue: list[dict[str, str]] = []
    checks: list[CheckResult] = []
    before_ep_mcp_len = len(workspace.read_mcp_trace())

    for step in episode.steps:
        if turn_num >= episode.max_turns:
            break
        if step.kind == "scripted_turn":
            assert step.prompt is not None
            turn_num += 1
            rec, session_id = _run_agent_turn(
                adapter,
                workspace,
                scenario,
                episode,
                turn_num=turn_num,
                prompt=step.prompt,
                session_id=session_id,
                config=config,
                harness_events_path=harness_events_path,
            )
            episode_turns.append(rec)
            dialogue.append({"role": "user", "content": step.prompt})
            dialogue.append({"role": "assistant", "content": rec.assistant_text})
            checks.extend(check_turn_invariants(scenario, rec))
            vault = Vault(workspace.vault_dir)
            for ta in step.turn_assertions:
                checks.append(evaluate_assertion(vault, ta, turn_rec=rec))
        else:
            assert step.persona is not None
            persona_turns_used = 0
            while persona_turns_used < step.max_turns and turn_num < episode.max_turns:
                persona_action: UserAction = next_persona_action(
                    adapter,
                    step.persona,
                    scenario,
                    workspace,
                    dialogue,
                    env=workspace.harness_env(),
                    model=config.model,
                    timeout_s=min(120, config.timeout_s),
                )
                if persona_action.op == "done":
                    dialogue.append({"role": "user_action", "content": f"done: {persona_action.reason}"})
                    break
                if persona_action.op in ("drop_raw", "obsidian_edit", "verify_human"):
                    applied = apply_human_action(workspace, scenario, persona_action)
                    dialogue.append({"role": "user_action", "content": json.dumps(applied, ensure_ascii=False)})
                    persona_turns_used += 1
                    continue
                if persona_action.op == "say" and persona_action.message:
                    turn_num += 1
                    persona_turns_used += 1
                    rec, session_id = _run_agent_turn(
                        adapter,
                        workspace,
                        scenario,
                        episode,
                        turn_num=turn_num,
                        prompt=persona_action.message,
                        session_id=session_id,
                        config=config,
                        harness_events_path=harness_events_path,
                    )
                    episode_turns.append(rec)
                    dialogue.append({"role": "user", "content": persona_action.message})
                    dialogue.append({"role": "assistant", "content": rec.assistant_text})
                    checks.extend(check_turn_invariants(scenario, rec))
                    vault = Vault(workspace.vault_dir)
                    for ta in step.turn_assertions:
                        checks.append(evaluate_assertion(vault, ta, turn_rec=rec))

    git_tag = f"episode-{episode_idx}"
    workspace.commit_all(f"sim: checkpoint {git_tag} ({episode.id})", as_human=False, tag=git_tag)

    vault = Vault(workspace.vault_dir)
    episode_mcp = workspace.read_mcp_trace()[before_ep_mcp_len:]

    checks.extend(check_episode_protocol_invariants(vault, episode_turns, episode_mcp))
    for assertion in episode.assertions:
        checks.append(evaluate_assertion(vault, assertion, episode_mcp=episode_mcp, episode_turns=episode_turns))

    tier1_passed = all(c.passed for c in checks if c.tier == "tier1")
    tier2_checks: list[CheckResult] = []
    if config.run_judge and episode.judge_rubrics and (tier1_passed or config.always_judge):
        tier2_checks = evaluate_judge_rubrics(
            adapter,
            vault,
            episode.judge_rubrics,
            dialogue,
            episode_mcp,
            env=workspace.harness_env(),
            model=config.model,
            timeout_s=min(120, config.timeout_s),
        )
        checks.extend(tier2_checks)

    tier2_passed = all(c.passed for c in tier2_checks)
    metrics = collect_episode_metrics(vault, episode_turns, episode_mcp)
    metrics["pre_actions"] = len(pre_log)

    return EpisodeResult(
        episode_id=episode.id,
        episode_index=episode_idx,
        passed=tier1_passed and tier2_passed,
        tier1_passed=tier1_passed,
        tier2_passed=tier2_passed,
        checks=tuple(checks),
        metrics=metrics,
        dialogue=tuple(dialogue),
        git_tag=git_tag,
    )


def run_trial(
    scenario: ScenarioSpec,
    config: TrialConfig,
    trial_dir: Path,
    *,
    adapter: HarnessAdapter | None = None,
    fork_spec: ForkSpec | None = None,
    repo_root: Path | None = None,
) -> TrialResult:
    """Execute one complete trial (all episodes or a forked suffix) in an isolated temp vault."""
    start = time.monotonic()
    trial_dir.mkdir(parents=True, exist_ok=True)
    harness_events_path = trial_dir / "harness_events.jsonl"
    active_adapter = adapter or get_harness_adapter(config.harness, sandbox=config.sandbox)

    workspace = TrialWorkspace(
        trial_dir,
        repo_root=repo_root,
        topology=scenario.topology,
        fail_mode=scenario.fail_mode,
    )

    episode_results: list[EpisodeResult] = []
    err_msg: str | None = None
    fork_meta: dict[str, Any] | None = None

    try:
        start_idx = 1
        if fork_spec is not None:
            if fork_spec.from_episode < 1 or fork_spec.from_episode > len(scenario.episodes):
                raise ValueError(
                    f"--from-episode {fork_spec.from_episode} out of range 1..{len(scenario.episodes)} for {scenario.id}"
                )
            base_tag = f"episode-{fork_spec.from_episode - 1}"
            workspace.fork_from_vault(
                fork_spec.source_vault,
                base_tag,
                refresh_shims=fork_spec.refresh_shims or config.refresh_shims,
                refresh_packs=scenario.packs if fork_spec.refresh_packs else (),
            )
            start_idx = fork_spec.from_episode
            fork_meta = {
                "source_vault": str(fork_spec.source_vault),
                "from_tag": base_tag,
                "from_episode": fork_spec.from_episode,
                "refresh_shims": fork_spec.refresh_shims or config.refresh_shims,
                "refresh_packs": fork_spec.refresh_packs,
            }
        else:
            workspace.setup_from_scenario(scenario)

        for idx in range(start_idx, len(scenario.episodes) + 1):
            ep = scenario.episodes[idx - 1]
            ep_res = _run_episode(scenario, ep, idx, workspace, active_adapter, config, harness_events_path)
            episode_results.append(ep_res)
    except Exception as exc:  # noqa: BLE001 -- capture trial-level crashes cleanly in TrialResult
        err_msg = f"{type(exc).__name__}: {exc}"

    elapsed_ms = int((time.monotonic() - start) * 1000)
    tier1_ok = err_msg is None and bool(episode_results) and all(ep.tier1_passed for ep in episode_results)
    tier2_ok = err_msg is None and bool(episode_results) and all(ep.tier2_passed for ep in episode_results)
    passed = tier1_ok and tier2_ok

    # Keep longitudinal vaults and failed vaults on disk by default for inspection/forking.
    should_keep = config.keep_vault or not passed or len(scenario.episodes) > 1
    if not should_keep and workspace.vault_dir.exists():
        shutil.rmtree(workspace.vault_dir, ignore_errors=True)

    result = TrialResult(
        scenario_id=scenario.id,
        topology=scenario.topology,
        harness=config.harness,
        model=config.model,
        trial_index=config.trial_index,
        passed=passed,
        tier1_passed=tier1_ok,
        tier2_passed=tier2_ok,
        duration_ms=elapsed_ms,
        trial_dir=str(trial_dir),
        vault_retained=workspace.vault_dir.is_dir(),
        episodes=tuple(episode_results),
        error=err_msg,
        forked_from=fork_meta,
    )
    atomic_write(trial_dir / "trial_result.json", json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n")
    return result


@dataclass(frozen=True)
class MatrixRequest:
    """Parameters for a multi-scenario, multi-harness, multi-trial matrix run."""

    scenarios: tuple[ScenarioSpec, ...]
    harnesses: tuple[str, ...]
    models: tuple[str | None, ...] = (None,)
    effort: str | None = None
    trials: int = 1
    jobs: int = 1
    timeout_s: int = 180
    run_judge: bool = True
    always_judge: bool = False
    sandbox: bool = True
    keep_vaults: bool = False
    adapters_override: dict[str, HarnessAdapter] = field(default_factory=dict)


def run_matrix(
    request: MatrixRequest,
    run_dir: Path,
    *,
    repo_root: Path | None = None,
) -> list[TrialResult]:
    """Execute every `(scenario, harness, model, trial)` cell with bounded parallelism."""
    run_dir.mkdir(parents=True, exist_ok=True)
    jobs_list: list[tuple[ScenarioSpec, TrialConfig, Path]] = []

    for scenario in request.scenarios:
        for harness in request.harnesses:
            for model in request.models:
                model_slug = (model or "default").replace("/", "_").replace(":", "_")
                for trial_idx in range(1, request.trials + 1):
                    t_dir = run_dir / "trials" / f"{scenario.id}__{harness}__{model_slug}__t{trial_idx}"
                    cfg = TrialConfig(
                        harness=harness,
                        model=model,
                        effort=request.effort,
                        trial_index=trial_idx,
                        timeout_s=request.timeout_s,
                        run_judge=request.run_judge,
                        always_judge=request.always_judge,
                        sandbox=request.sandbox,
                        keep_vault=request.keep_vaults,
                    )
                    jobs_list.append((scenario, cfg, t_dir))

    results: list[TrialResult] = []
    max_workers = max(1, min(request.jobs, len(jobs_list) or 1))
    if max_workers == 1:
        for scenario, cfg, t_dir in jobs_list:
            results.append(
                run_trial(
                    scenario,
                    cfg,
                    t_dir,
                    adapter=request.adapters_override.get(cfg.harness),
                    repo_root=repo_root,
                )
            )
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    run_trial,
                    scenario,
                    cfg,
                    t_dir,
                    adapter=request.adapters_override.get(cfg.harness),
                    repo_root=repo_root,
                )
                for scenario, cfg, t_dir in jobs_list
            ]
            for fut in as_completed(futures):
                results.append(fut.result())

    results.sort(key=lambda r: (r.scenario_id, r.harness, r.model or "", r.trial_index))
    return results
