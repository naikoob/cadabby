# Cadabby

> **Epistemically Auditable LLM Wiki Engine for Humans & AI Agents**

Cadabby is a zero-dependency, local-first engine and Model Context Protocol (MCP) server for maintaining living, high-density knowledge vaults. It enables AI agents (Claude Code, Google Antigravity, OpenHands, etc.) and humans (via Obsidian or CLI) to collaboratively build, cross-reference, and audit knowledge graphs anchored by Open Knowledge Format (OKF) epistemic trust tiers.

---

## Key Highlights

- **Zero Runtime Dependencies**: Built with 100% pure Python standard library (`CPython >= 3.11`). No pip dependencies.
- **Flat Canonical Synthesis**: `wiki/` is strictly flat (`wiki/*.md`); physical subdirectories in `wiki/` are forbidden. Navigation topology is editorial via Maps of Content (`type: moc`).
- **Autonomous Cognitive Domains**: Partition knowledge into independent cognitive domains (e.g., `customers/`, `projects/`) governed by localized `{domain}/AGENTS.md` manifests and arbitrary nested folder structures.
- **Disposable SQLite FTS5 Cache**: Ephemeral, high-performance full-text search and 1-hop graph traversals. Delete `.cadabby/cache.db` at any time with zero data loss.
- **Epistemic Trust Tiers**: Every note carries cryptographically bound attestation (`human-reviewed`, `machine-confirmed`, `stale-verified`, or `unverified`).
- **Drift-Induced Downgrade**: If an agent or user alters note prose without re-verification, its trust tier automatically downgrades to `stale-verified` (verification debt).
- **Deterministic Gap Report**: `index.md` is a focused worklist of entry points, unfiled notes, raw queue, and verification debt—never a bloated catalog.
- **Normative Six-Gate Linting**: Automated validation for schema, layout, link consistency, provenance, graph connectivity, and verification integrity.
- **Universal Harness Portability**: Works out-of-the-box with Claude Code (`.mcp.json`), Antigravity (native plugin & subagents), Gemini CLI, and Obsidian.

---

## 1. Installation

Cadabby is a command-line application, so install it as a tool rather than as a
library. Either of these puts `cadabby` on your `PATH` in its own isolated
environment, leaving your system Python untouched:

```bash
uv tool install cadabby    # recommended
pipx install cadabby       # equivalent
```

Verify:

```bash
cadabby --version
cadabby --help
```

> **Why not `pip install`?** It works, but it drops Cadabby into whichever
> environment happens to be active, which makes the install easy to lose track of
> and easy to break with an unrelated upgrade. Nothing imports `cadabby` as a
> library, so there is no reason to put it on an interpreter's import path.

Cadabby has **zero runtime dependencies** (pure CPython >= 3.11 standard
library), so installation never pulls in a transitive dependency tree.

### Upgrading from 0.4.2

0.5.0 grows the MCP surface to eight tools and lines the CLI up with it. `vault_graph` is new: link structure without note text, for one note's neighborhood or across every MOC. `vault_ground` now reads `raw/` sources, and `vault_status` returns the worklists themselves (`queues`). Breaking changes:

- `vault_ground`'s `cids` is now `targets`, and `cadabby ground` takes the same names.
- `vault_update_note` no longer takes `append_section` or `replace_section`, and `cadabby update` no longer takes `--append-section` or `--replace-section`. Pass them as entries in `edits` / `--edits`: `[{"op": "append_section", "heading": "...", "body": "..."}]`.
- `vault_scaffold_note`, `vault_update_note`, and `vault_verify_note` now return structured JSON objects (`cid`, `rel_path`, `trust_tier`, `source_hash`, `warnings`, and `already_verified` on `vault_verify_note`) instead of plain confirmation prose, so callers can chain `source_hash` directly into `expected_hash` without re-grounding. `cadabby scaffold --json`, `cadabby update --json`, and `cadabby verify --json` emit the same JSON payloads.
- `cadabby log` is removed. `log.md` records the write tools and nothing else.
- `cadabby graph` takes a target or `--mocs`. Its JSON output gains neighbor metadata and per-list totals.
- CLI `--actor` on `scaffold` and `update` now validates the `<kind>:<id>` grammar at parse time and refuses `human:*` (human attestation remains exclusively `cadabby verify --human` on an interactive TTY).

An agent that sends an old argument name is told the new one. After upgrading the package, in each vault:

1. Run `cadabby install --all` to refresh the engine-owned runbooks and the plugin, whose skill lists the eight tools.
2. Only if you wrote parameter names into your own `AGENTS.md` or `CLAUDE.md` (the stock templates don't): rename `cids` to `targets` and replace section parameters with `edits`.

### Upgrading from 0.4.1

0.4.2 adds folder subtree moves (`vault_move_note` / `cadabby move` with a trailing `/`) and `archive/` domain support (`0.5×` search multiplier, active-first stem resolution, and worklist exclusion). After upgrading the package, in each vault:

1. Run `cadabby install --all` to refresh the engine-owned runbooks and plugin.
2. Optional: if your `.cadabby.json` defines a custom `ranking` block and you want explicit `archive/` downranking configured in the file (the engine already defaults `ranking.domain.archive` to `0.5`), add `"domain": {"archive": 0.5}` under `"ranking"`.

### Upgrading from 0.4.0

0.4.1 changes no tools, flags or file formats. After upgrading the package, in each vault:

1. Run `cadabby install --all` to refresh the engine-owned runbooks and plugin.
2. In the vault's own `AGENTS.md` (user-owned, never overwritten), change
   `vault_search(query, type_="moc")` to `vault_search(query, type="moc")`. The server
   ignores `type_`, so MOC searches following the old line silently returned every note type.
3. Optional: adopt the new, much shorter `AGENTS.md` template, which routes task
   procedures to the runbooks. Run `cadabby init` into a scratch folder to see it, and
   carry over any edits of your own. New vaults get it automatically.

### Upgrading from 0.3.x

0.4.0 folds `vault_lint` into `vault_status` (`lint: true`) and adds
`vault_move_note`. The cache rebuilds itself; your vault needs two touches:

1. Run `cadabby install --all` in each vault to refresh the engine-owned skills,
   command shims and plugin.
2. In the vault's own `AGENTS.md` / `CLAUDE.md` (user-owned, never overwritten),
   replace `vault_lint` with `vault_status` with `lint: true`, and mention
   `vault_move_note` for renames and moves.

### Contributing

Working on Cadabby itself:

```bash
git clone https://github.com/naikoob/cadabby.git
cd cadabby
uv sync                    # or: pip install -e .

# Fast parallel test execution across all CPU cores (~15s):
python3 tests/run_parallel.py

# Canonical sequential test suite:
PYTHONPATH=src python3 -m unittest discover tests
```

---

## 2. Initializing a Vault

To scaffold a complete, production-ready knowledge vault:

```bash
# Initialize a new vault with Obsidian integration:
cadabby init --vault my-vault --name my-vault --obsidian
cd my-vault
```

This creates a standardized 3-layer vault layout:

```
my-vault/
├── .cadabby.json         # Vault configuration, trust multipliers & identities
├── .mcp.json             # Universal MCP server config (for Claude Code, Cursor, etc.)
├── AGENTS.md             # Canonical constitution / operational rules for all AI agents
├── CLAUDE.md             # Thin pointer delegating to AGENTS.md
├── GEMINI.md             # Thin pointer delegating to AGENTS.md
├── STYLE.md              # Vault-specific prose and citation guidelines
├── index.md              # Deterministic gap report (entry points, unfiled notes, raw queue, verification debt)
├── log.md                # Append-only activity ledger
│
├── raw/                  # Ground truth sources (PDFs, raw text, research papers)
│
├── wiki/                 # Flat canonical knowledge domain (strictly wiki/*.md)
│   ├── architecture.md   # Concepts, entities, syntheses (typed via frontmatter)
│   └── systems-moc.md    # Maps of Content (type: moc) governing vault topology
│
├── customers/            # (Optional) Cognitive domain with autonomous AGENTS.md
│   ├── AGENTS.md         # Domain constitution & schema rules
│   └── acme-corp/        # Flexible, arbitrary nested subdirectory layout
│
├── templates/            # (Optional) Starter note templates, excluded from discovery
│
├── .agents/skills/       # Reusable skills: librarian and technician
├── .claude/commands/     # Claude Code slash commands (/ingest, /vault-status, /vault-lint)
└── .obsidian/            # (Optional) Pre-tuned Obsidian desktop settings
```

### Adopting an Existing Obsidian Vault

Cadabby can initialize directly over an existing Obsidian vault **without modifying your notes or `.obsidian/` settings**:

```bash
cadabby init --vault /path/to/your-obsidian-vault
```

- **Non-destructive by default**: Existing `.obsidian/` settings, notes, and attachments stay untouched. Cadabby adds `.cadabby.json`, `.mcp.json`, `AGENTS.md`, `STYLE.md`, `index.md`, `log.md`, `raw/`, `wiki/`, `.agents/`, and `.claude/` (re-running without `--force` skips files that already exist).
- **Existing folders become domains**: Top-level note folders (e.g. `projects/`, `notes/`, `research/`) are discovered automatically as permissive cognitive domains with arbitrary nesting.
- **Obsidian Templates compatibility**: If `.obsidian/templates.json` already names a template folder, Cadabby excludes it from indexing automatically. Omit `--obsidian-templates` if your vault already stores regular Markdown notes in `templates/`, since Cadabby refuses to hide an existing `templates/` folder containing notes (§7.5).
- **Gradual schema adoption**: Run `cadabby lint --vault /path/to/your-obsidian-vault` to see which legacy notes are missing OKF frontmatter (`type`, `title`, `description`, `status`). Existing notes still index and search cleanly while you migrate over time or via `@technician`.
- **Cross-machine Git / Obsidian Sync**: `.mcp.json` and `.agents/plugins/cadabby/mcp_config.json` record local executable and `--vault` paths for your machine. After cloning or syncing onto another computer, run `cadabby doctor` (or `cadabby install --check`) to inspect paths and `cadabby install --all` to re-bind them automatically without `--force`.

---

## 3. How to Use Cadabby

### Workflow A: Using Google Antigravity

1. **Install the Antigravity plugin**:
   ```bash
   cadabby install --antigravity
   ```
2. Open the vault in Antigravity. The plugin provides:
   - An MCP sidecar running `cadabby mcp`.
   - Two specialized personas:
     - **`@librarian`**: Researches raw sources, checks prior knowledge, scaffolds notes, and resolves links.
     - **`@technician`**: Runs `vault_status(lint=true)`, repairs links, moves misplaced notes, and tracks verification debt.

### Workflow B: Using AI Agents (Claude Code, Cursor, Windsurf)

1. **Drop a ground truth document** into `raw/`:
   ```bash
   cp ~/Downloads/attention-paper.pdf raw/attention-paper.pdf
   ```

2. **Start your agent inside the vault directory**:
   ```bash
   claude
   ```
   *Claude Code automatically reads `.mcp.json`, launches `cadabby mcp`, and reads `CLAUDE.md` $\rightarrow$ `AGENTS.md`.*

3. **Interact naturally using slash commands or chat**:
   ```
   > /ingest raw/attention-paper.pdf
   ```
   The agent will:
   - Call `vault_search` to check if related concepts already exist.
   - Call `vault_ground` to inspect existing notes and their 1-hop links.
   - Call `vault_scaffold_note` to draft `wiki/flash-attention.md` citing `raw/attention-paper.pdf`.
   - Add `[[wikilinks]]` to existing notes and suitable Maps of Content (`[[ai-systems-moc]]`).
   - Call `vault_verify_note` stamping the note with `agent:claude-code`.
   *(The `index.md` gap report and the `log.md` ledger are kept up to date implicitly; no manual sync needed).*

### Workflow C: Human Reading & Editing (Obsidian & CLI)

1. Open `my-vault/` in **Obsidian**:
   - Wikilinks `[[note-stem]]` resolve automatically across the flat wiki and nested cognitive domains.
   - `index.md` acts as your gap report, while Maps of Content (`type: moc`) curate navigation topology.
   - The **core Templates plugin** works as-is. Cadabby reads `.obsidian/templates.json`, skips the folder it names so your templates are never mistaken for notes, and can scaffold from them:
     ```bash
     cadabby scaffold "Flash Attention" --type concept --desc "IO-aware attention" --template concept
     ```
     The template's body is used with `{{title}}` substituted; its frontmatter is discarded, because OKF frontmatter is engine-owned. Foam's `.foam/templates/` needs no configuration.
   - To start from Cadabby's own note shape, scaffold the starters once:
     ```bash
     cadabby init --vault my-vault --obsidian-templates
     ```
     This writes `templates/Concept.md` and `templates/MOC.md` and points Obsidian at them, so *Insert template* produces correct OKF frontmatter. It is opt-in because it reserves `templates/`, which would otherwise be a normal cognitive domain; an existing template folder is honored instead, and a `templates/` that already holds notes is refused rather than swallowed. Starters fill `title` but leave `description` empty — the plugin cannot prompt for it — so a fresh note fails `cadabby lint` with `FIELD_MISSING` until you write one. That is deliberate: a `TODO` placeholder would pass lint and quietly seed a field that feeds search ranking.
2. **Review and certify notes**:
   When a human inspects a note and certifies its accuracy:
   ```bash
   cadabby verify wiki/flash-attention --human
   ```
   *This binds the attestation to the exact `sha256` of the note body and upgrades its trust tier to `human-reviewed` ($2.0\times$ search boost).*
3. **If anyone edits the note body**:
   Cadabby automatically detects the SHA-256 mismatch and demotes the note to `stale-verified` (verification debt), prompting re-review.

---

## 4. Cognitive Domains & Domain Manifests

Cadabby supports modular, multi-domain knowledge architectures. While `wiki/` serves as the canonical knowledge base with a strictly flat layout governed by Maps of Content (MOCs), you can partition knowledge into independent **Cognitive Domains** simply by creating top-level directories (e.g. `customers/`, `projects/`, `research/`, `team/`). Custom domains fully support arbitrary nested directory structures.

### Creating a Cognitive Domain with `AGENTS.md`

Drop an `AGENTS.md` file into the root of any top-level domain folder to configure validation schemas and define agent directives:

```markdown
---
description: Customer accounts, CRM dossiers, and stakeholders
allowed_types:
  - account
  - stakeholder
  - interaction
require_sources: false
---

# Customers Domain Directives

1. Every customer note must include account tier and primary contact.
2. Link stakeholder profiles using `[[Stakeholder-Name]]`.
3. Do not store sensitive secrets or credentials in dossiers.
```

### Manifest Configuration Options

| Field | Type | Default | Purpose |
| :--- | :---: | :---: | :--- |
| `description` | string | `"<Domain> domain"` | Human-readable domain description. |
| `allowed_types` | list[str] | `null` (unrestricted) | Allowed `type:` values in frontmatter. Violations trigger `ENUM_INVALID` in `cadabby lint`. |
| `require_sources`| bool | `false` | When `true`, notes in this domain must specify non-empty `sources: [...]`. |

### Permissive vs. Strict Domains
- **Canonical `wiki/` Domain**: Strictly flat (`wiki/*.md`). Dynamic open typing by default (unless restricted by `wiki/AGENTS.md`). Governed by Maps of Content (`type: moc`).
- **Permissive Domains** (no `AGENTS.md` or `allowed_types: null`): Any non-empty note type and any folder hierarchy are allowed without triggering lint errors.
- **Strict Domains** (`allowed_types` specified): Linter enforces valid types, while allowing cross-domain wikilinks (`[[Note-Stem]]`) to resolve smoothly across all domains. Custom domains support nested folders.

> **Every discovered domain is searchable.** There is no per-domain opt-out: exclusion happens before discovery (reserved names, dot-prefixed directories, build folders), so anything that became a domain is knowledge you put in the vault deliberately. To narrow a query, pass `--domain` / `domain` at the call site rather than hiding content from every future search. See `SPECIFICATION.md` §2.2.

### Step-by-Step: Creating a New Cognitive Domain

1. **Choose a Top-Level Directory Name**: Pick a domain name at the vault root (e.g. `customers/`, `projects/`, `research/`). Ensure the name does not conflict with reserved engine directories (`raw/`, `log/`, `.cadabby/`, `.obsidian/`, `.git/`, `.agents/`, `.claude/`, or environment folders like `.venv/`).
2. **Create the Domain Manifest (Optional but Recommended)**: Create `{domain}/AGENTS.md` to define schema validation and operational directives:
   ```bash
   mkdir -p customers
   cat << 'EOF' > customers/AGENTS.md
   ---
   description: "Customer accounts and dossiers"
   allowed_types:
     - account
     - contact
   require_sources: false
   ---
   # Customer Directives
   Cross-link all accounts to primary contact notes.
   EOF
   ```
3. **Scaffold Notes in the Domain**:
   - **Via CLI**:
     ```bash
     cadabby scaffold "Acme-Corp" --domain customers --type account --description "Enterprise account dossier"
     ```
   - **Via MCP**:
     Call `vault_scaffold_note(title="Acme-Corp", domain="customers", type="account", description="Enterprise account dossier")`.
4. **Verify Domain Discovery & Epistemic Health**:
   ```bash
   cadabby status
   ```
   The status report displays registered domains, their note counts, and schema status.
5. **Validate Schemas & Integrity**:
   ```bash
   cadabby lint
   ```
   The linter validates note frontmatter against the domain's `allowed_types` and layout rules.

### How AI Agents Consume Domain Directives
- **MCP Resources**: Cadabby exposes `vault://domains` (inventory of all discovered domains) and `domain://{name}/directives` (the markdown body of `{domain}/AGENTS.md`).
- **Grounding Enrichment**: When an agent calls `vault_ground` on a note, Cadabby automatically embeds the note's domain definition and localized directives into the response payload.

---

## 5. MCP Architecture (8 Tools & 2 Resources)

Conforming to §5.1-§5.2 of the Technical Specification, Cadabby exposes exactly **8 atomic tools** and **2 dynamic resources** to AI agents:

### Atomic Tools

| Tool | Purpose |
| :--- | :--- |
| **`vault_search`** | Epistemic BM25 full-text search with trust tier boosts, domain filters, and status multipliers. |
| **`vault_ground`** | Retrieves note content, localized domain directives, and 1-hop graph neighborhood (links, backlinks, sources), or a `raw/` source's text and the notes citing it. |
| **`vault_status`** | Vault health check: tier counts, domain breakdown, verification debt, unprocessed `raw/` files, `finding_counts` from the six lint gates, and `queues` listing the work itself (sources to ingest, unfiled notes, debt split into agent-payable and human-owed); `lint=true` returns the findings themselves. |
| **`vault_graph`** | Link structure without note text: a note's 1- and 2-hop neighborhood, co-citations and coupling with trust tiers, or every MOC's link counts and overlaps for splits and merges. |
| **`vault_scaffold_note`** | Scaffolds a new typed note in any domain with valid OKF frontmatter and generated attribution. |
| **`vault_update_note`** | Non-destructive frontmatter patch and an atomic list of body `edits` (replace text, replace or append a `##` section) with optimistic lock. |
| **`vault_move_note`** | Moves or renames a note or folder subtree (`prefix/`) and repoints every link to it; dry-run by default, with each affected note's trust tier before and after and a `plan_token` that binds the apply to the plan shown. |
| **`vault_verify_note`** | Cryptographically binds an `agent:<client_id>` attestation to the body SHA-256 (refuses `human:*`). |

### Dynamic Resources

| Resource URI | MIME Type | Description |
| :--- | :--- | :--- |
| **`vault://domains`** | `application/json` | Real-time inventory of all discovered cognitive domains, descriptions, and schema flags. |
| **`domain://{domain}/directives`** | `text/markdown` | Localized operational instructions and guidelines from `{domain}/AGENTS.md`. |

---

## 6. CLI Command Reference

The first eight commands mirror the eight MCP tools; the rest are operator commands.

| Command | Description | Example |
| :--- | :--- | :--- |
| `cadabby search` | Epistemic BM25 search with trust boosts & domain filters | `cadabby search "attention mechanism" --domain wiki` |
| `cadabby ground` | Retrieve note content and 1-hop neighborhood, or a `raw/` source and the notes citing it | `cadabby ground wiki/Attention raw/paper.md#Results` |
| `cadabby status` | Report note counts, trust tiers, verification debt, and the worklists; `--lint` adds every finding | `cadabby status --lint` |
| `cadabby graph` | Link structure without note text: a note's neighborhood, or `--mocs` for every MOC's link counts and overlaps | `cadabby graph wiki/Attention` |
| `cadabby scaffold` | Scaffold a new typed note in any domain, optionally with initial prose (`--body`) or from an Obsidian template (`--template`) | `cadabby scaffold "Transformer" --type concept --domain wiki --desc "Attention model"` |
| `cadabby update` | Patch frontmatter and apply an atomic list of body edits | `cadabby update wiki/Transformer --edits '[{"op":"replace_section","heading":"Overview","body":"New text"}]'` |
| `cadabby move` | Move or rename a note or folder subtree (`prefix/`) and repoint its links (dry-run by default; `--apply --plan-token <t>` writes what the dry run showed; a trailing `/` moves into a folder or moves a folder subtree) | `cadabby move wiki/Transformer customers/acme/ --apply --plan-token 3f9c…` |
| `cadabby verify` | Stamp cryptographic attestation on note | `cadabby verify wiki/Transformer --human` |
| `cadabby init` | Scaffold a new vault with all config & skills, optionally with Obsidian starter templates (`--obsidian-templates`) | `cadabby init --vault my-vault --obsidian` |
| `cadabby install` | Register MCP configs (`--antigravity`, `--claude`), install standalone skill (`--skill`), or run diagnostics (`--check`) | `cadabby install --antigravity` |
| `cadabby doctor` | Read-only check of Python/FTS5 runtime, vault config, harness bindings, and shims (alias: `install --check`) | `cadabby doctor --json` |
| `cadabby domains` | List discovered cognitive domains or inspect one domain's directives (`vault://domains` / `domain://{name}/directives`) | `cadabby domains customers` |
| `cadabby mcp` | Launch the JSON-RPC 2.0 stdio MCP server | `cadabby mcp` |
| `cadabby lint` | Run the six normative epistemic linting gates across all domains (`--strict` fails on warnings; `--domain` scopes to one domain) | `cadabby lint --strict --domain wiki` |
| `cadabby sync` | Scan files, update SQLite cache & rebuild `index.md` | `cadabby sync` |
| `cadabby audit` | Check Git blame provenance of human attestations | `cadabby audit --require-signed` |

The root parser also accepts `--version` / `-V` to print the installed Cadabby version.

### Pre-commit Integration

Cadabby ships a [`.pre-commit-hooks.yaml`](.pre-commit-hooks.yaml) at the repository root with `cadabby-lint`, `cadabby-lint-strict`, and `cadabby-audit` hooks:

```yaml
repos:
  - repo: https://github.com/naikoob/cadabby
    rev: v0.5.7
    hooks:
      - id: cadabby-lint        # or cadabby-lint-strict to fail on warnings
      - id: cadabby-audit       # verify human:* endorsements against Git authorship
```

---

## 7. Epistemic Trust Tiers

| Tier | Multiplier | Description |
| :--- | :---: | :--- |
| `human-reviewed` | **$2.0\times$** | Certified by a validated human reviewer. Body matches `sha256`. |
| `machine-confirmed` | **$1.2\times$** | Synthesized and verified by an automated AI agent. |
| `stale-verified` | **$1.0\times$** | Previously verified, but note prose drifted without re-review (verification debt). |
| `unverified` | **$1.0\times$** | Newly drafted or imported without verification. |

Status and domain multipliers apply on top of trust tiers:
- `evergreen` / `active`: **$1.0\times$**
- `draft`: **$0.9\times$**
- `completed`: **$0.85\times$**
- `deprecated` / `abandoned`: **$0.4\times$**
- `archive` domain: **$0.5\times$** (compounds with status, e.g. a `completed` note in `archive/` scores $0.85 \times 0.5 = 0.425\times$)

---

## 8. Development & Testing

Cadabby uses standard-library `unittest` with **zero test dependencies**:

```bash
# Fast parallel test execution across all CPU cores (~15s):
python3 tests/run_parallel.py

# Parallel execution with verbose output or target filtering:
python3 tests/run_parallel.py -v
python3 tests/run_parallel.py test_cache

# Canonical sequential test suite:
PYTHONPATH=src python3 -m unittest discover tests
```

