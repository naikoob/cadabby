"""Hybrid user driver: out-of-band human vault actions + LLM User Persona turns."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from cadabby.fsutil import atomic_write, contained
from sim.harnesses import HarnessAdapter
from sim.pty_human import run_human_verify
from sim.schema import PersonaSpec, ScenarioSpec, UserAction, parse_user_action
from sim.workspace import TrialWorkspace

USER_ACTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["op"],
    "properties": {
        "op": {"type": "string", "enum": ["say", "drop_raw", "obsidian_edit", "verify_human", "done"]},
        "message": {"type": "string"},
        "src": {"type": "string"},
        "dst": {"type": "string"},
        "rel_path": {"type": "string"},
        "mode": {"type": "string", "enum": ["write", "append", "replace"]},
        "content": {"type": "string"},
        "old": {"type": "string"},
        "new": {"type": "string"},
        "cid": {"type": "string"},
        "method": {"type": "string"},
        "reason": {"type": "string"},
    },
    "additionalProperties": False,
}


def apply_human_action(
    workspace: TrialWorkspace,
    scenario: ScenarioSpec,
    action: UserAction,
) -> dict[str, Any]:
    """Execute one out-of-band human action (`drop_raw`, `obsidian_edit`, `verify_human`) and commit as human."""
    if action.op == "drop_raw":
        assert action.src is not None and action.dst is not None
        src_file = scenario.scenario_dir / "staged_raw" / action.src
        if not src_file.is_file():
            raise FileNotFoundError(f"Staged raw file not found: {src_file}")
        dst_file = contained(workspace.vault_dir, workspace.vault_dir / action.dst)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        sha = workspace.commit_all(f"human: drop {action.dst}", as_human=True)
        return {"op": "drop_raw", "src": action.src, "dst": action.dst, "commit_sha": sha}

    if action.op == "obsidian_edit":
        assert action.rel_path is not None and action.mode is not None
        target = contained(workspace.vault_dir, workspace.vault_dir / action.rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if action.mode == "write":
            assert action.content is not None
            atomic_write(target, action.content)
        elif action.mode == "append":
            assert action.content is not None
            existing = target.read_text("utf-8") if target.is_file() else ""
            atomic_write(target, existing + action.content)
        elif action.mode == "replace":
            assert action.old is not None and action.new is not None
            existing = target.read_text("utf-8")
            if action.old not in existing:
                raise ValueError(f"obsidian_edit replace target {action.old!r} not found in {action.rel_path}")
            atomic_write(target, existing.replace(action.old, action.new, 1))
        sha = workspace.commit_all(f"human: obsidian edit {action.rel_path}", as_human=True)
        return {"op": "obsidian_edit", "rel_path": action.rel_path, "mode": action.mode, "commit_sha": sha}

    if action.op == "verify_human":
        assert action.cid is not None
        res = run_human_verify(
            workspace.vault_dir,
            action.cid,
            method=action.method,
            repo_root=workspace.repo_root,
        )
        sha = workspace.commit_all(f"human: verify {action.cid}", as_human=True)
        return {
            "op": "verify_human",
            "cid": action.cid,
            "actor": res.actor,
            "body_hash": res.body_hash,
            "commit_sha": sha,
        }

    raise ValueError(f"apply_human_action only executes out-of-band actions, got op={action.op!r}")


def _list_staged_raw(scenario: ScenarioSpec) -> list[str]:
    staged_dir = scenario.scenario_dir / "staged_raw"
    if not staged_dir.is_dir():
        return []
    return sorted(str(p.relative_to(staged_dir).as_posix()) for p in staged_dir.rglob("*") if p.is_file())


def _list_vault_markdown(vault_dir: Path) -> list[str]:
    paths: list[str] = []
    for p in sorted(vault_dir.rglob("*.md")):
        rel = p.relative_to(vault_dir).as_posix()
        if rel.startswith((".", "log/")):
            continue
        paths.append(rel)
    return paths


def next_persona_action(
    adapter: HarnessAdapter,
    persona: PersonaSpec,
    scenario: ScenarioSpec,
    workspace: TrialWorkspace,
    dialogue: list[dict[str, str]],
    *,
    env: dict[str, str],
    model: str | None = None,
    timeout_s: int = 90,
) -> UserAction:
    """Query the structured-JSON User Simulator for the next simulated human action."""
    staged = _list_staged_raw(scenario)
    notes = _list_vault_markdown(workspace.vault_dir)
    prompt = (
        "You are simulating a human knowledge-vault user interacting with an AI assistant "
        "managing a Cadabby vault.\n\n"
        f"Role: {persona.role}\n"
        f"Goal: {persona.goal}\n"
        f"Allowed operations: {list(persona.allowed_ops)}\n"
        f"Available staged_raw files: {staged}\n"
        f"Current vault markdown files: {notes}\n\n"
        "Conversation so far in this session:\n"
        f"{json.dumps(dialogue, indent=2, ensure_ascii=False)}\n\n"
        "Choose EXACTLY ONE next action as a JSON object conforming to the schema. "
        "Do NOT call any tools, read files, or run commands — decide purely from the context above.\n"
        "- Use op='say' with `message` to reply to the assistant.\n"
        "- Use op='verify_human' with `cid` if you decide to personally sign a note in your terminal.\n"
        "- Use op='drop_raw' with `src` (from staged_raw) and `dst` ('raw/...') to drop a new source.\n"
        "- Use op='done' with `reason` as soon as your goal is achieved or blocked.\n"
        "Never choose an op outside Allowed operations."
    )
    raw = adapter.call_structured_json(prompt, USER_ACTION_JSON_SCHEMA, env=env, model=model, timeout_s=timeout_s)
    action = parse_user_action(raw, "persona_action", scenario.scenario_dir)
    if action.op not in persona.allowed_ops:
        return UserAction(op="done", reason=f"Persona emitted disallowed op {action.op!r}; stopping safely")
    return action
