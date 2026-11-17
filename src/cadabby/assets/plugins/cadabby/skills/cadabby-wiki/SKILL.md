---
name: cadabby-wiki
description: Progressive disclosure skill for interacting with a Cadabby LLM Wiki vault.
---

# Cadabby LLM Wiki Vault

When working in a folder containing `.cadabby.json` (or bootstrapping one with `cadabby init` on user consent):

1. **Constitution**: Read `AGENTS.md` and `STYLE.md` in the vault root first (or `references/AGENTS.md` and `references/STYLE.md` alongside this skill if absent) for trust rules and task-to-runbook routing.
2. **Tools**: Prefer the Cadabby MCP tools (`vault_search`, `vault_ground`, `vault_status`, `vault_graph`, `vault_scaffold_note`, `vault_update_note`, `vault_move_note`, `vault_verify_note`) rather than direct file edits. If MCP is unavailable when running as a standalone skill, invoke the matching CLI verbs (`cadabby <verb> --json`, passing `--actor agent:<id>` on writes, or `uvx cadabby ...`) rather than editing note files directly.
3. **No Forgery**: Never attempt a `human:*` attestation; give the user `cadabby verify <cid> --human` instead.
4. **Unverified Supplements**: Fence unsupported content in `> [!WARNING] Unverified Supplement (not attested in raw/)`; do not verify a note while such a callout stands (the engine refuses with `VERIFICATION_REFUSED`: leave it unverified, never retry under another `method`), and never clear existing `verified:` entries.
5. **Personas**: `librarian` (`.agents/skills/librarian/SKILL.md`, or `references/librarian.md` alongside this skill) handles ingestion, writing, and linking; `technician` (`.agents/skills/technician/SKILL.md`, or `references/technician.md` alongside this skill) handles diagnostics, linting, debt, and moves.
6. **No Server, No Trust Claims**: Without the MCP tools or the `cadabby` CLI, report the vault offline, never infer `trust_tier` from frontmatter or `log.md`, and write nothing (`cadabby status --json` and `cadabby lint --json` are read-only checks when the CLI is present).
