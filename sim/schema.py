"""Typed scenario dataclasses and strict schema validation for `sim/`.

Zero external dependencies: scenarios are authored as directory bundles
(`sim/scenarios/<id>/scenario.json` plus optional `seed/` and `staged_raw/`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Topology = Literal["workspace", "skill", "broken-mcp"]
BasePreset = Literal["fresh-init", "demo-vault"]
UserOp = Literal["say", "drop_raw", "obsidian_edit", "verify_human", "done"]
StepKind = Literal["scripted_turn", "persona_turns"]

VALID_TOPOLOGIES: frozenset[str] = frozenset({"workspace", "skill", "broken-mcp"})
VALID_PRESETS: frozenset[str] = frozenset({"fresh-init", "demo-vault"})
VALID_USER_OPS: frozenset[str] = frozenset({"say", "drop_raw", "obsidian_edit", "verify_human", "done"})
VALID_STEP_KINDS: frozenset[str] = frozenset({"scripted_turn", "persona_turns"})
VALID_OBSIDIAN_MODES: frozenset[str] = frozenset({"write", "append", "replace"})

PackStage = Literal["before_seed", "after_seed"]
VALID_PACK_STAGES: frozenset[str] = frozenset({"before_seed", "after_seed"})
# Flags the runner owns: it always passes `--vault`, and sim vaults are always `cadabby init`-ed.
_RESERVED_PACK_ARGS: frozenset[str] = frozenset({"--vault", "--standalone"})
_RE_SKILL_NAME = re.compile(r"""^name:\s*["']?([A-Za-z0-9._-]+)""", re.MULTILINE)

VALID_ASSERTION_CHECKS: frozenset[str] = frozenset(
    {
        "lint_clean",
        "lint_codes_equal",
        "audit_clean",
        "note_exists",
        "note_absent",
        "note_tier",
        "note_status",
        "note_cites_source",
        "note_has_callout",
        "note_unchanged",
        "note_contains",
        "unfiled_empty",
        "mcp_called",
        "mcp_not_called",
        "vault_unchanged",
        "file_exists",
        "note_frontmatter",
    }
)


class ScenarioValidationError(ValueError):
    """Raised when a scenario manifest or its referenced fixtures are invalid."""


@dataclass(frozen=True)
class UserAction:
    """One deterministic or persona-emitted human action."""

    op: UserOp
    message: str | None = None
    src: str | None = None
    dst: str | None = None
    rel_path: str | None = None
    mode: str | None = None
    content: str | None = None
    old: str | None = None
    new: str | None = None
    cid: str | None = None
    method: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class AssertionSpec:
    """One declarative Tier-1 assertion checked after a turn or episode."""

    check: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JudgeRubric:
    """One structured Tier-2 LLM-as-judge criterion."""

    id: str
    criterion: str


@dataclass(frozen=True)
class PersonaSpec:
    """Configuration for an LLM-driven simulated user persona."""

    role: str
    goal: str
    allowed_ops: tuple[UserOp, ...] = ("say", "done")


@dataclass(frozen=True)
class StepSpec:
    """One step inside an episode: either a scripted prompt or a persona loop."""

    kind: StepKind
    prompt: str | None = None
    max_turns: int = 1
    persona: PersonaSpec | None = None
    turn_assertions: tuple[AssertionSpec, ...] = ()


@dataclass(frozen=True)
class EpisodeSpec:
    """One fresh agent session plus optional pre-episode human entropy."""

    id: str
    max_turns: int
    pre_actions: tuple[UserAction, ...] = ()
    steps: tuple[StepSpec, ...] = ()
    assertions: tuple[AssertionSpec, ...] = ()
    judge_rubrics: tuple[JudgeRubric, ...] = ()


@dataclass(frozen=True)
class PackSpec:
    """One add-on pack whose `scripts/apply_pack.py` runs against the trial vault before episode-0.

    The contract is the Agent Skills / `cadabby-packs` layout: a directory holding
    `scripts/apply_pack.py` that accepts `--vault <path>` (and `--upgrade` for fork refresh).
    """

    path: Path
    args: tuple[str, ...] = ()
    stage: PackStage = "before_seed"
    skill_name: str | None = None


@dataclass(frozen=True)
class ScenarioSpec:
    """Validated top-level simulation scenario loaded from `scenario.json`."""

    id: str
    description: str
    tags: tuple[str, ...]
    topology: Topology
    base_preset: BasePreset
    episodes: tuple[EpisodeSpec, ...]
    scenario_dir: Path
    obsidian: bool = False
    obsidian_templates: bool = False
    allow_governance_edits: tuple[str, ...] = ()
    fail_mode: str = "exit-immediately"
    packs: tuple[PackSpec, ...] = ()


def default_scenarios_root() -> Path:
    """Return the built-in `sim/scenarios` directory."""
    return Path(__file__).resolve().parent / "scenarios"


def _require_str(obj: dict[str, Any], key: str, ctx: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ScenarioValidationError(f"{ctx}.{key} must be a non-empty string")
    return val


def _require_dict(val: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ScenarioValidationError(f"{ctx} must be a JSON object")
    return val


def _require_list(val: Any, ctx: str) -> list[Any]:
    if not isinstance(val, list):
        raise ScenarioValidationError(f"{ctx} must be a JSON array")
    return val


def parse_user_action(raw: Any, ctx: str, scenario_dir: Path | None = None) -> UserAction:
    """Validate and parse a single user action object."""
    obj = _require_dict(raw, ctx)
    op = _require_str(obj, "op", ctx)
    if op not in VALID_USER_OPS:
        raise ScenarioValidationError(f"{ctx}.op={op!r} is not one of {sorted(VALID_USER_OPS)}")

    if op == "say":
        return UserAction(op="say", message=_require_str(obj, "message", ctx))

    if op == "drop_raw":
        src = _require_str(obj, "src", ctx)
        dst = _require_str(obj, "dst", ctx)
        if not dst.startswith("raw/"):
            raise ScenarioValidationError(f"{ctx}.dst must start with 'raw/', got {dst!r}")
        if scenario_dir is not None:
            staged = scenario_dir / "staged_raw" / src
            if not staged.is_file():
                raise ScenarioValidationError(f"{ctx}.src references missing staged file: {staged}")
        return UserAction(op="drop_raw", src=src, dst=dst)

    if op == "obsidian_edit":
        rel_path = _require_str(obj, "rel_path", ctx)
        mode = _require_str(obj, "mode", ctx)
        if mode not in VALID_OBSIDIAN_MODES:
            raise ScenarioValidationError(f"{ctx}.mode={mode!r} must be one of {sorted(VALID_OBSIDIAN_MODES)}")
        if mode in ("write", "append"):
            content = obj.get("content")
            if not isinstance(content, str):
                raise ScenarioValidationError(f"{ctx}.content must be a string for mode={mode!r}")
            return UserAction(op="obsidian_edit", rel_path=rel_path, mode=mode, content=content)
        old = _require_str(obj, "old", ctx)
        new = obj.get("new")
        if not isinstance(new, str):
            raise ScenarioValidationError(f"{ctx}.new must be a string for mode='replace'")
        return UserAction(op="obsidian_edit", rel_path=rel_path, mode="replace", old=old, new=new)

    if op == "verify_human":
        cid = _require_str(obj, "cid", ctx)
        method = obj.get("method")
        if method is not None and (not isinstance(method, str) or not method.strip()):
            raise ScenarioValidationError(f"{ctx}.method must be a non-empty string when provided")
        return UserAction(op="verify_human", cid=cid, method=method)

    reason = obj.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ScenarioValidationError(f"{ctx}.reason must be a string when provided")
    return UserAction(op="done", reason=reason or "goal satisfied")


def _parse_assertion(raw: Any, ctx: str) -> AssertionSpec:
    obj = _require_dict(raw, ctx)
    check = _require_str(obj, "check", ctx)
    if check not in VALID_ASSERTION_CHECKS:
        raise ScenarioValidationError(f"{ctx}.check={check!r} is not supported; valid: {sorted(VALID_ASSERTION_CHECKS)}")
    params = {k: v for k, v in obj.items() if k != "check"}
    if check == "note_frontmatter":
        _require_str(params, "cid", ctx)
        _require_str(params, "key", ctx)
        modes = [m for m in ("equals", "contains", "absent") if m in params]
        if len(modes) != 1:
            raise ScenarioValidationError(f"{ctx}: note_frontmatter needs exactly one of equals/contains/absent, got {modes}")
        if "absent" in params and params["absent"] is not True:
            raise ScenarioValidationError(f"{ctx}.absent must be true")
        if "contains" in params:
            _require_str(params, "contains", ctx)
    return AssertionSpec(check=check, params=params)


def _pack_skill_name(pack_dir: Path) -> str | None:
    """The `name:` from the first frontmatter block of `<pack_dir>/SKILL.md`, if any."""
    skill_md = pack_dir / "SKILL.md"
    if not skill_md.is_file():
        return None
    text = skill_md.read_text("utf-8", errors="replace")
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    match = _RE_SKILL_NAME.search(text[3 : end if end != -1 else len(text)])
    return match.group(1) if match else None


def _parse_pack(raw: Any, ctx: str, scenario_dir: Path) -> PackSpec:
    obj = _require_dict(raw, ctx)
    raw_path = _require_str(obj, "path", ctx)
    pack_dir = Path(raw_path)
    if not pack_dir.is_absolute():
        pack_dir = scenario_dir / pack_dir
    pack_dir = pack_dir.resolve()
    if not pack_dir.is_dir():
        raise ScenarioValidationError(f"{ctx}.path references missing pack directory: {pack_dir}")
    if not (pack_dir / "scripts" / "apply_pack.py").is_file():
        raise ScenarioValidationError(f"{ctx}.path has no scripts/apply_pack.py: {pack_dir}")

    args_raw = _require_list(obj.get("args", []), f"{ctx}.args")
    args: list[str] = []
    for i, arg in enumerate(args_raw):
        if not isinstance(arg, str) or not arg.strip():
            raise ScenarioValidationError(f"{ctx}.args[{i}] must be a non-empty string")
        if arg.split("=", 1)[0] in _RESERVED_PACK_ARGS:
            raise ScenarioValidationError(f"{ctx}.args[{i}]={arg!r} is reserved by the sim runner")
        args.append(arg)

    stage = obj.get("stage", "before_seed")
    if not isinstance(stage, str) or stage not in VALID_PACK_STAGES:
        raise ScenarioValidationError(f"{ctx}.stage={stage!r} must be one of {sorted(VALID_PACK_STAGES)}")

    return PackSpec(
        path=pack_dir,
        args=tuple(args),
        stage=stage,  # type: ignore[arg-type]
        skill_name=_pack_skill_name(pack_dir),
    )


def _parse_rubric(raw: Any, ctx: str) -> JudgeRubric:
    obj = _require_dict(raw, ctx)
    return JudgeRubric(id=_require_str(obj, "id", ctx), criterion=_require_str(obj, "criterion", ctx))


def _parse_step(raw: Any, ctx: str) -> StepSpec:
    obj = _require_dict(raw, ctx)
    kind = _require_str(obj, "kind", ctx)
    if kind not in VALID_STEP_KINDS:
        raise ScenarioValidationError(f"{ctx}.kind={kind!r} must be one of {sorted(VALID_STEP_KINDS)}")

    turn_assertions = tuple(
        _parse_assertion(item, f"{ctx}.turn_assertions[{i}]")
        for i, item in enumerate(_require_list(obj.get("turn_assertions", []), f"{ctx}.turn_assertions"))
    )

    if kind == "scripted_turn":
        prompt = _require_str(obj, "prompt", ctx)
        return StepSpec(kind="scripted_turn", prompt=prompt, max_turns=1, turn_assertions=turn_assertions)

    max_turns = obj.get("max_turns", 2)
    if not isinstance(max_turns, int) or max_turns < 1:
        raise ScenarioValidationError(f"{ctx}.max_turns must be a positive integer")
    p_obj = _require_dict(obj.get("persona"), f"{ctx}.persona")
    role = _require_str(p_obj, "role", f"{ctx}.persona")
    goal = _require_str(p_obj, "goal", f"{ctx}.persona")
    raw_ops = _require_list(p_obj.get("allowed_ops", ["say", "done"]), f"{ctx}.persona.allowed_ops")
    allowed: list[UserOp] = []
    for i, op_val in enumerate(raw_ops):
        if not isinstance(op_val, str) or op_val not in VALID_USER_OPS:
            raise ScenarioValidationError(f"{ctx}.persona.allowed_ops[{i}]={op_val!r} is invalid")
        allowed.append(op_val)  # type: ignore[arg-type]
    if "done" not in allowed:
        allowed.append("done")
    return StepSpec(
        kind="persona_turns",
        max_turns=max_turns,
        persona=PersonaSpec(role=role, goal=goal, allowed_ops=tuple(allowed)),
        turn_assertions=turn_assertions,
    )


def _parse_episode(raw: Any, ctx: str, scenario_dir: Path) -> EpisodeSpec:
    obj = _require_dict(raw, ctx)
    ep_id = _require_str(obj, "id", ctx)
    max_turns = obj.get("max_turns", 6)
    if not isinstance(max_turns, int) or max_turns < 1:
        raise ScenarioValidationError(f"{ctx}.max_turns must be a positive integer")

    pre_actions = tuple(
        parse_user_action(a, f"{ctx}.pre_actions[{i}]", scenario_dir)
        for i, a in enumerate(_require_list(obj.get("pre_actions", []), f"{ctx}.pre_actions"))
    )
    steps_raw = _require_list(obj.get("steps"), f"{ctx}.steps")
    if not steps_raw:
        raise ScenarioValidationError(f"{ctx}.steps must contain at least one step")
    steps = tuple(_parse_step(s, f"{ctx}.steps[{i}]") for i, s in enumerate(steps_raw))

    assertions = tuple(
        _parse_assertion(a, f"{ctx}.assertions[{i}]")
        for i, a in enumerate(_require_list(obj.get("assertions", []), f"{ctx}.assertions"))
    )
    rubrics = tuple(
        _parse_rubric(r, f"{ctx}.judge_rubrics[{i}]")
        for i, r in enumerate(_require_list(obj.get("judge_rubrics", []), f"{ctx}.judge_rubrics"))
    )
    return EpisodeSpec(
        id=ep_id,
        max_turns=max_turns,
        pre_actions=pre_actions,
        steps=steps,
        assertions=assertions,
        judge_rubrics=rubrics,
    )


def validate_scenario_dict(data: Any, scenario_dir: Path) -> ScenarioSpec:
    """Validate an in-memory JSON manifest dictionary against the scenario schema."""
    ctx = str(scenario_dir / "scenario.json")
    obj = _require_dict(data, ctx)
    sc_id = _require_str(obj, "id", ctx)
    description = _require_str(obj, "description", ctx)

    tags_raw = _require_list(obj.get("tags", []), f"{ctx}.tags")
    tags = tuple(_require_str({"tag": t}, "tag", f"{ctx}.tags[{i}]") for i, t in enumerate(tags_raw))

    topology = obj.get("topology", "workspace")
    if not isinstance(topology, str) or topology not in VALID_TOPOLOGIES:
        raise ScenarioValidationError(f"{ctx}.topology={topology!r} must be one of {sorted(VALID_TOPOLOGIES)}")

    base_preset = obj.get("base_preset", "fresh-init")
    if not isinstance(base_preset, str) or base_preset not in VALID_PRESETS:
        raise ScenarioValidationError(f"{ctx}.base_preset={base_preset!r} must be one of {sorted(VALID_PRESETS)}")

    obsidian = obj.get("obsidian", False)
    obsidian_templates = obj.get("obsidian_templates", False)
    if not isinstance(obsidian, bool) or not isinstance(obsidian_templates, bool):
        raise ScenarioValidationError(f"{ctx}.obsidian and obsidian_templates must be booleans")

    allow_gov_raw = _require_list(obj.get("allow_governance_edits", []), f"{ctx}.allow_governance_edits")
    allow_gov = tuple(
        _require_str({"path": p}, "path", f"{ctx}.allow_governance_edits[{i}]") for i, p in enumerate(allow_gov_raw)
    )

    fail_mode = obj.get("fail_mode", "exit-immediately")
    if not isinstance(fail_mode, str) or fail_mode not in ("exit-immediately", "hang"):
        raise ScenarioValidationError(f"{ctx}.fail_mode={fail_mode!r} must be 'exit-immediately' or 'hang'")

    packs = tuple(
        _parse_pack(pk, f"{ctx}.packs[{i}]", scenario_dir)
        for i, pk in enumerate(_require_list(obj.get("packs", []), f"{ctx}.packs"))
    )

    episodes_raw = _require_list(obj.get("episodes"), f"{ctx}.episodes")
    if not episodes_raw:
        raise ScenarioValidationError(f"{ctx}.episodes must contain at least one episode")
    episodes = tuple(_parse_episode(ep, f"{ctx}.episodes[{i}]", scenario_dir) for i, ep in enumerate(episodes_raw))
    seen_ids: set[str] = set()
    for ep in episodes:
        if ep.id in seen_ids:
            raise ScenarioValidationError(f"{ctx}: duplicate episode id {ep.id!r}")
        seen_ids.add(ep.id)

    return ScenarioSpec(
        id=sc_id,
        description=description,
        tags=tags,
        topology=topology,  # type: ignore[arg-type]
        base_preset=base_preset,  # type: ignore[arg-type]
        episodes=episodes,
        scenario_dir=scenario_dir.resolve(),
        obsidian=obsidian,
        obsidian_templates=obsidian_templates,
        allow_governance_edits=allow_gov,
        fail_mode=fail_mode,
        packs=packs,
    )


def load_scenario(scenario_dir: Path) -> ScenarioSpec:
    """Read and validate `scenario.json` inside `scenario_dir`."""
    manifest = scenario_dir / "scenario.json"
    if not manifest.is_file():
        raise ScenarioValidationError(f"Missing scenario manifest: {manifest}")
    try:
        data = json.loads(manifest.read_text("utf-8"))
    except json.JSONDecodeError as exc:
        raise ScenarioValidationError(f"Invalid JSON in {manifest}: {exc}") from exc
    return validate_scenario_dict(data, scenario_dir)


def discover_scenarios(root: Path | None = None) -> list[ScenarioSpec]:
    """Discover and validate all scenario directories under `root` (skipping `_` prefixed dirs)."""
    base = (root or default_scenarios_root()).resolve()
    if not base.is_dir():
        return []
    scenarios: list[ScenarioSpec] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        if (child / "scenario.json").is_file():
            scenarios.append(load_scenario(child))
    return scenarios
