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
- **Preflight contamination guard**: refuses runs if host-global Cadabby plugins/MCP entries/skills (`~/.gemini/antigravity/plugins/cadabby`, `~/.claude.json`, `~/.agents/skills/cadabby-wiki`) would mask vault-scoped issues (override with `--allow-global-contamination`).

## Authoring a New Scenario

Create `sim/scenarios/<id>/`:

```text
sim/scenarios/<id>/
├── scenario.json      # topology, base_preset, episodes, pre_actions, steps, assertions, judge_rubrics
├── seed/              # optional files overlaid onto the initialized vault before episode-0
└── staged_raw/        # raw source files dropped during episodes via {"op": "drop_raw", ...}
```

Run `PYTHONPATH=src:. python3 -m sim validate` and `python3 tests/run_parallel.py test_sim` to verify the manifest schema before running against live harnesses.
