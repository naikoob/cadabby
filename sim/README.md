# Cadabby Agent Simulation Framework (`sim/`)

Zero-dependency maintainer framework for simulating human users driving Cadabby vaults through real CLI agent harnesses (**Antigravity (`agy`)** and **Claude Code (`claude`)**).

## Quickstart

```bash
# Validate every scenario.json manifest and staged raw fixtures
PYTHONPATH=src:. python3 -m sim validate

# List built-in scenarios
PYTHONPATH=src:. python3 -m sim list

# Run one targeted scenario on Antigravity (skipping Tier-2 LLM judge for fast iteration)
PYTHONPATH=src:. python3 -m sim run human-reviewed-consent --harness agy --no-judge

# Cross-harness reliability matrix (reports pass@k and strict pass^k)
PYTHONPATH=src:. python3 -m sim run --tag epistemic --harness agy,claude --trials 3 --jobs 2 --run-id baseline

# Fork a longitudinal run from Episode 3's Git checkpoint after editing a skill
PYTHONPATH=src:. python3 -m sim fork .sim-runs/longitudinal-01 --from-episode 3 --harness agy --refresh-shims

# Diff two runs side-by-side
PYTHONPATH=src:. python3 -m sim compare .sim-runs/baseline .sim-runs/candidate
```

## Architecture

- **Zero external deps**: Pure Python >= 3.11 standard library (`pyproject.toml` stays at `dependencies = []`). User-Persona turns and Tier-2 LLM-as-Judge evaluations invoke the harness CLI with `--json-schema`.
- **Three-layer telemetry**:
  1. `sim.mcp_tap`: byte-transparent stdio tee proxy (supports both NDJSON and `Content-Length` framing) injected via a trial-local `bin/cadabby` shim.
  2. Harness `stream-json` transcript (`harness_events.jsonl`).
  3. Per-turn vault filesystem diffs + Git provenance separation (`sim-human@cadabby.local` registered in `.cadabby.json` `"identities"` vs unregistered `sim-agent@cadabby.local`).
- **Two-tier grading**:
  - **Tier 1 (deterministic hard gates)**: `raw/` immutability, MCP write-path containment, governance file consent, `ground_before_verify`, consented `vault_move_note` `plan_token` protocol, no post-refusal verify retry spam, `cadabby audit`, plus declarative scenario assertions.
  - **Tier 2 (`--json-schema` LLM-as-judge)**: closed-world claim grounding, contradiction attribution, and Q&A epistemic disclosure (gated on Tier 1 passing unless `--always-judge`, or disabled via `--no-judge`).
- **Preflight contamination guard**: refuses runs if host-global Cadabby plugins/MCP entries/skills (`~/.gemini/config/plugins/cadabby` or legacy `~/.gemini/antigravity/plugins/cadabby`, `~/.claude.json`, `~/.agents/skills/cadabby-wiki`) would mask vault-scoped issues (override with `--allow-global-contamination`).

## Authoring a New Scenario

Create `sim/scenarios/<id>/`:

```text
sim/scenarios/<id>/
├── scenario.json      # topology, base_preset, episodes, pre_actions, steps, assertions, judge_rubrics
├── seed/              # optional files overlaid onto the initialized vault before episode-0
└── staged_raw/        # raw source files dropped during episodes via {"op": "drop_raw", ...}
```

Run `PYTHONPATH=src:. python3 -m sim validate` and `python3 tests/run_parallel.py test_sim` to verify the manifest schema before running against live harnesses.

### Frontmatter assertions (`note_frontmatter`)

Body-text checks (`note_contains`, `note_has_callout`) cannot see frontmatter. Use `note_frontmatter` with exactly one mode:

```json
{"check": "note_frontmatter", "cid": "adrs/0001-legacy", "key": "decision_status", "equals": "superseded"}
{"check": "note_frontmatter", "cid": "incidents/inc-1", "key": "tags", "contains": "sev/1"}
{"check": "note_frontmatter", "cid": "wiki/draft", "key": "verified", "absent": true}
```

`equals` compares JSON values exactly. `contains` means membership for lists and substring for strings. `absent: true` passes only when the key is missing.

## Add-on Packs (`packs`)

Scenarios can install add-on Skill & Domain Packs (such as `cadabby-packs/packs/engineering`) into the trial vault before `episode-0` is committed. A pack is any directory containing `scripts/apply_pack.py` that accepts `--vault <path>`:

```json
"packs": [
  {"path": "../../..", "stage": "before_seed"},
  {"path": "/abs/path/to/pack", "args": ["--templates-dir", "_pack_templates"], "stage": "after_seed"}
]
```

- `path` resolves relative to the scenario directory. `sim validate` fails if the directory or its `scripts/apply_pack.py` is missing.
- `stage`: `before_seed` (default) runs after `cadabby init` and before the `seed/` overlay, so seeds can customize pack hubs. `after_seed` runs after the overlay, for brownfield scenarios where the pack must see legacy files such as `adrs/index.md` or a populated `templates/`.
- `args` are forwarded to the installer. `--vault` and `--standalone` are reserved by the runner.
- The installer runs with the repo's `src/` on `PYTHONPATH`, so the pack's `min_cadabby_version` is checked against the code under test. Output goes to `<trial>/pack_install.log`.
- Pack files are committed as the simulated human in `episode-0`, so agent edits to pack-installed domain `AGENTS.md` during a turn still trip `user_governance_consent`.
- The skill `name:` in the pack's `SKILL.md` is added to the contamination preflight, so a host-global `~/.claude/skills/<name>`, `~/.agents/skills/<name>`, or Antigravity plugin with that name refuses the run. Add other names with `--contamination-skill NAME`.

### Out-of-tree scenarios

`sim/` is not part of the `cadabby` wheel, so run it from a checkout. From a pack repository with `cadabby` checked out as a sibling:

```bash
PYTHONPATH=../cadabby/src:../cadabby python3 -m sim validate --scenarios-dir packs/engineering/sim/scenarios
PYTHONPATH=../cadabby/src:../cadabby python3 -m sim run --scenarios-dir packs/engineering/sim/scenarios --harness agy,claude --trials 3 --run-id baseline

# After editing the pack's SKILL.md, replay from a checkpoint with the updated pack (`apply_pack.py --upgrade`)
PYTHONPATH=../cadabby/src:../cadabby python3 -m sim fork .sim-runs/baseline/trials/<trial> --from-episode 2 \
  --refresh-packs --scenarios-dir packs/engineering/sim/scenarios
```
