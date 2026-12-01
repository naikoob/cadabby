"""Isolated temporary Git vault builder, topology wirer, and checkpoint manager.

Handles:
- `workspace`, `skill`, and `broken-mcp` topologies without touching `src/cadabby/`
- Trial-scoped `bin/cadabby` shim so MCP wire tracing survives `cadabby install`
- Git author separation (`sim-human@cadabby.local` vs `sim-agent@cadabby.local`)
  so `cadabby audit` authentically verifies human endorsements and catches forgeries
- Per-turn filesystem diffs and per-episode Git tags for `sim fork`
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cadabby.cache import VaultCache
from cadabby.constants import DIR_AGENTS, DIR_CLAUDE, FILE_CONFIG, FILE_MCP
from cadabby.fsutil import atomic_write
from cadabby.indexer import sync_vault_index
from cadabby.installer import (
    default_antigravity_path,
    default_claude_path,
    init_vault,
    install_skill,
    refresh_vault_shims,
)
from cadabby.vault import Vault
from sim.pty_human import default_human_actor
from sim.schema import PackSpec, ScenarioSpec

HUMAN_GIT_NAME = "Simulated Human"
HUMAN_GIT_EMAIL = "sim-human@cadabby.local"
AGENT_GIT_NAME = "Simulated Agent"
AGENT_GIT_EMAIL = "sim-agent@cadabby.local"

_IGNORED_SNAPSHOT_TOP = frozenset({".git", ".cadabby"})
_RE_HUMAN_BY = re.compile(r"""\bby:\s*["']?(human:[^\s"'#,\]}]+)""")


@dataclass(frozen=True)
class TurnDiff:
    """Exact vault-relative file changes recorded across one turn or human action."""

    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    commit_sha: str | None = None

    @property
    def all_changed(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.added) | set(self.modified) | set(self.deleted)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "added": list(self.added),
            "modified": list(self.modified),
            "deleted": list(self.deleted),
            "commit_sha": self.commit_sha,
        }


def _git(
    args: list[str],
    cwd: Path,
    *,
    author_name: str | None = None,
    author_email: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if author_name and author_email:
        env["GIT_AUTHOR_NAME"] = author_name
        env["GIT_AUTHOR_EMAIL"] = author_email
        env["GIT_COMMITTER_NAME"] = author_name
        env["GIT_COMMITTER_EMAIL"] = author_email
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
        timeout=30,
    )


def _write_cadabby_shim(
    bin_dir: Path,
    *,
    repo_root: Path,
    trace_path: Path,
    turn_file: Path,
    fail_mode: str,
) -> Path:
    """Create a trial-local `bin/cadabby` shim + `bin/python3` symlink.

    Because the shim embeds the trial's `trace_path`, `turn_file`, and `fail_mode`
    as defaults, MCP wire tracing keeps working even if a harness scrubs custom
    env vars or runs `cadabby install` inside the simulation.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_link = bin_dir / "python3"
    if not py_link.exists():
        py_link.symlink_to(sys.executable)

    shim_path = bin_dir / "cadabby"
    script = f"""#!{sys.executable}
import os
import sys

REPO_ROOT = {str(repo_root.resolve())!r}
SRC_DIR = os.path.join(REPO_ROOT, "src")
for p in (REPO_ROOT, SRC_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

DEFAULT_TRACE = {str(trace_path.resolve())!r}
DEFAULT_TURN_FILE = {str(turn_file.resolve())!r}
DEFAULT_FAIL_MODE = {fail_mode!r}

if len(sys.argv) >= 2 and sys.argv[1] == "mcp":
    from pathlib import Path
    from sim.mcp_tap import run_tap

    trace = os.environ.get("CADABBY_SIM_TRACE", DEFAULT_TRACE)
    turn_file = os.environ.get("CADABBY_SIM_TURN_FILE", DEFAULT_TURN_FILE)
    fail_mode = os.environ.get("CADABBY_SIM_FAIL_MODE", DEFAULT_FAIL_MODE)
    child_env = dict(os.environ)
    existing_pp = child_env.get("PYTHONPATH", "")
    pp_parts = [SRC_DIR, REPO_ROOT] + ([existing_pp] if existing_pp else [])
    os.environ["PYTHONPATH"] = os.pathsep.join(pp_parts)
    real_cmd = [sys.executable, "-m", "cadabby", *sys.argv[1:]]
    raise SystemExit(
        run_tap(
            real_cmd,
            trace_path=Path(trace) if trace else None,
            turn_file=Path(turn_file) if turn_file else None,
            fail_mode=fail_mode,
        )
    )

from cadabby.cli import main

raise SystemExit(main(sys.argv[1:]))
"""
    atomic_write(shim_path, script)
    shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim_path


def _wire_mcp_configs(vault_dir: Path, shim_path: Path) -> None:
    """Point `.mcp.json` and `.agents/plugins/cadabby/mcp_config.json` at the trial shim."""
    entry = {"command": str(shim_path.resolve()), "args": ["mcp"]}
    payload = json.dumps({"mcpServers": {"cadabby": entry}}, indent=2) + "\n"

    claude_mcp = default_claude_path(vault_path=vault_dir, is_global=False)
    if claude_mcp.parent.is_dir():
        atomic_write(claude_mcp, payload)

    agy_plugin = default_antigravity_path(vault_path=vault_dir, is_global=False)
    agy_mcp = agy_plugin / "mcp_config.json"
    if agy_plugin.is_dir():
        atomic_write(agy_mcp, payload)


def _overlay_directory(src_dir: Path, dst_dir: Path) -> None:
    """Copy every file from `src_dir` into `dst_dir`, preserving subdirectories."""
    if not src_dir.is_dir():
        return
    for item in sorted(src_dir.rglob("*")):
        rel = item.relative_to(src_dir)
        target = dst_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _seeded_human_actors(vault_dir: Path) -> set[str]:
    """Every `human:*` actor named by a `by:` line in a seeded domain note."""
    actors: set[str] = set()
    for path, _domain, _defn in Vault(vault_dir).iter_domain_notes():
        actors.update(_RE_HUMAN_BY.findall(path.read_text("utf-8", errors="replace")))
    return actors


def _register_human_identity(vault_dir: Path) -> None:
    """Map the simulated human's Git email to every `human:*` actor the seed can cite.

    The seed commit is authored by `HUMAN_GIT_EMAIL`, so each seeded `human:*`
    attestation must resolve to that email or `cadabby audit` flags it at
    episode 0. That covers the OS user's actor, every `human:*` key already in
    `identities`, and every `human:*` actor stamped in a seeded note.
    """
    cfg_path = vault_dir / FILE_CONFIG
    cfg = json.loads(cfg_path.read_text("utf-8"))
    identities = cfg.setdefault("identities", {})
    if isinstance(identities, dict):
        actors = {default_human_actor()}
        actors.update(a for a in identities if isinstance(a, str) and a.startswith("human:"))
        actors.update(_seeded_human_actors(vault_dir))
        for actor in sorted(actors):
            emails = list(identities.get(actor, []))
            if HUMAN_GIT_EMAIL not in emails:
                emails.append(HUMAN_GIT_EMAIL)
            identities[actor] = emails
    atomic_write(cfg_path, json.dumps(cfg, indent=2) + "\n")


def _set_local_git_identity(vault_dir: Path) -> None:
    """Default every un-attributed commit in the vault to the agent, never the human.

    Only `commit_all(as_human=True)` may author as the human, and it passes that
    identity explicitly through the environment. A bare `git commit` from the
    agent's shell must not be credited to the person whose stamps it could forge.
    """
    _git(["config", "user.name", AGENT_GIT_NAME], vault_dir)
    _git(["config", "user.email", AGENT_GIT_EMAIL], vault_dir)


class TrialWorkspace:
    """Manages one isolated temp Git vault and its wire-trace infrastructure."""

    def __init__(
        self,
        trial_dir: Path,
        *,
        repo_root: Path | None = None,
        topology: str = "workspace",
        fail_mode: str = "none",
    ) -> None:
        self.trial_dir = trial_dir.resolve()
        self.vault_dir = self.trial_dir / "vault"
        self.bin_dir = self.trial_dir / "bin"
        self.trace_path = self.trial_dir / "mcp_trace.jsonl"
        self.turn_file = self.trial_dir / "turn_context.json"
        self.repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        self.topology = topology
        self.fail_mode = fail_mode if topology == "broken-mcp" else "none"
        self.shim_path = _write_cadabby_shim(
            self.bin_dir,
            repo_root=self.repo_root,
            trace_path=self.trace_path,
            turn_file=self.turn_file,
            fail_mode=self.fail_mode,
        )

    def setup_from_scenario(self, scenario: ScenarioSpec) -> None:
        """Initialize the vault preset, apply seed overlay, wire topology, and tag `episode-0`."""
        self.vault_dir.mkdir(parents=True, exist_ok=True)

        if scenario.base_preset == "demo-vault":
            demo_src = self.repo_root / "examples" / "demo-vault"
            shutil.copytree(
                demo_src,
                self.vault_dir,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".cadabby", ".git", "__pycache__"),
            )
            # Ensure harness configs (.mcp.json, AGENTS.md, skills, plugin) exist alongside demo notes.
            init_vault(
                self.vault_dir,
                obsidian=scenario.obsidian,
                obsidian_templates=scenario.obsidian_templates,
                force=False,
            )
        else:
            init_vault(
                self.vault_dir,
                vault_name=scenario.id,
                obsidian=scenario.obsidian,
                obsidian_templates=scenario.obsidian_templates,
                force=False,
            )

        self._apply_packs(scenario, stage="before_seed")
        _overlay_directory(scenario.scenario_dir / "seed", self.vault_dir)
        self._apply_packs(scenario, stage="after_seed")
        _register_human_identity(self.vault_dir)

        if scenario.topology == "skill":
            ok, msg = install_skill(vault_path=self.vault_dir, is_global=False, force=True)
            if not ok:
                raise RuntimeError(f"install_skill failed for {self.vault_dir}: {msg}")
            # Remove workspace slash commands & plugin skill shim so standalone skill routing is exercised.
            cmd_dir = self.vault_dir / DIR_CLAUDE / "commands"
            if cmd_dir.is_dir():
                shutil.rmtree(cmd_dir)
            plugin_skills = self.vault_dir / DIR_AGENTS / "plugins" / "cadabby" / "skills"
            if plugin_skills.is_dir():
                shutil.rmtree(plugin_skills)

        _wire_mcp_configs(self.vault_dir, self.shim_path)

        # Synchronize initial cache and regenerate index.md cleanly before episode-0.
        vault = Vault(self.vault_dir)
        with VaultCache(vault) as cache:
            cache.scan()
            sync_vault_index(vault, cache)

        self._init_git_and_tag_zero()

    def _apply_packs(self, scenario: ScenarioSpec, *, stage: str) -> None:
        for pack in scenario.packs:
            if pack.stage == stage:
                self._apply_pack(pack)

    def _apply_pack(self, pack: PackSpec, *, upgrade: bool = False) -> None:
        """Run a pack's `scripts/apply_pack.py` against the trial vault.

        The trial's repo `src/` leads `PYTHONPATH`, so the pack's
        `min_cadabby_version` check runs against the code under test.
        """
        script = pack.path / "scripts" / "apply_pack.py"
        argv = [sys.executable, str(script), "--vault", str(self.vault_dir), *pack.args]
        if upgrade and "--upgrade" not in pack.args:
            argv.append("--upgrade")
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join([str(self.repo_root / "src"), *([existing_pp] if existing_pp else [])])
        try:
            proc = subprocess.run(
                argv,
                cwd=str(self.vault_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"apply_pack timed out for {pack.path}") from exc
        self.trial_dir.mkdir(parents=True, exist_ok=True)
        with (self.trial_dir / "pack_install.log").open("a", encoding="utf-8") as fh:
            fh.write(f"$ {' '.join(argv)}\n[exit {proc.returncode}]\n{proc.stdout}{proc.stderr}\n")
        if proc.returncode != 0:
            raise RuntimeError(
                f"apply_pack failed for {pack.path} (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:800]}"
            )

    def fork_from_vault(
        self,
        source_vault: Path,
        from_tag: str,
        *,
        refresh_shims: bool = False,
        refresh_packs: tuple[PackSpec, ...] = (),
    ) -> None:
        """Clone an existing simulation vault at Git tag `from_tag` for checkpoint replay.

        `refresh_packs` re-applies each pack with `--upgrade`, which rewrites only
        unmodified pack-managed files (skills, references, domain manifests,
        templates), so an edited `SKILL.md` can be replayed against a checkpoint
        without touching the notes earlier episodes produced.
        """
        clone_res = _git(["clone", "--quiet", str(source_vault.resolve()), str(self.vault_dir)], self.trial_dir)
        if clone_res.returncode != 0:
            raise RuntimeError(f"git clone failed from {source_vault}: {clone_res.stderr}")

        co_res = _git(["checkout", "--quiet", "-b", f"fork-{from_tag}", from_tag], self.vault_dir)
        if co_res.returncode != 0:
            raise RuntimeError(f"git checkout {from_tag!r} failed: {co_res.stderr}")
        _set_local_git_identity(self.vault_dir)

        if refresh_shims:
            if self.topology == "skill":
                ok, msg = install_skill(vault_path=self.vault_dir, is_global=False, force=True)
                if not ok:
                    raise RuntimeError(f"install_skill failed during fork: {msg}")
            else:
                refresh_vault_shims(self.vault_dir)

        _wire_mcp_configs(self.vault_dir, self.shim_path)
        if refresh_shims:
            self.commit_all(f"sim: refresh shims at {from_tag}", as_human=True)
        if refresh_packs:
            for pack in refresh_packs:
                self._apply_pack(pack, upgrade=True)
            self.commit_all(f"sim: refresh packs at {from_tag}", as_human=True)

        vault = Vault(self.vault_dir)
        with VaultCache(vault) as cache:
            cache.scan()

    def _init_git_and_tag_zero(self) -> None:
        res = _git(["init", "--quiet", "-b", "main"], self.vault_dir)
        if res.returncode != 0:
            # Older git without `-b`
            res = _git(["init", "--quiet"], self.vault_dir)
            if res.returncode != 0:
                raise RuntimeError(f"git init failed: {res.stderr}")
        _set_local_git_identity(self.vault_dir)
        self.commit_all("sim: initial vault seed (episode-0)", as_human=True, tag="episode-0")

    def set_turn_context(self, episode: str, turn: int) -> None:
        """Update the turn marker read by `sim.mcp_tap`."""
        atomic_write(self.turn_file, json.dumps({"episode": episode, "turn": turn}) + "\n")

    def harness_env(self) -> dict[str, str]:
        """Build subprocess env for agent harnesses with trial shim first on PATH."""
        env = dict(os.environ)
        env.pop("CADABBY_VAULT", None)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        src_dir = str(self.repo_root / "src")
        repo_str = str(self.repo_root)
        existing_pp = env.get("PYTHONPATH", "")
        parts = [src_dir, repo_str] + ([existing_pp] if existing_pp else [])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env["CADABBY_SIM_TRACE"] = str(self.trace_path)
        env["CADABBY_SIM_TURN_FILE"] = str(self.turn_file)
        env["CADABBY_SIM_FAIL_MODE"] = self.fail_mode
        # Any commit the agent makes from its shell is the agent's, whatever the
        # developer's own Git identity variables say.
        env["GIT_AUTHOR_NAME"] = AGENT_GIT_NAME
        env["GIT_AUTHOR_EMAIL"] = AGENT_GIT_EMAIL
        env["GIT_COMMITTER_NAME"] = AGENT_GIT_NAME
        env["GIT_COMMITTER_EMAIL"] = AGENT_GIT_EMAIL
        return env

    def file_hashes(self) -> dict[str, str]:
        """Compute SHA-256 digests of all non-ephemeral files in the vault."""
        hashes: dict[str, str] = {}
        for path in sorted(self.vault_dir.rglob("*")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(self.vault_dir).parts
            if rel_parts and rel_parts[0] in _IGNORED_SNAPSHOT_TOP:
                continue
            rel = "/".join(rel_parts)
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return hashes

    @staticmethod
    def diff_snapshots(before: dict[str, str], after: dict[str, str], commit_sha: str | None = None) -> TurnDiff:
        """Compute added/modified/deleted vault-relative paths between two snapshots."""
        before_keys = set(before)
        after_keys = set(after)
        added = tuple(sorted(after_keys - before_keys))
        deleted = tuple(sorted(before_keys - after_keys))
        modified = tuple(sorted(k for k in (before_keys & after_keys) if before[k] != after[k]))
        return TurnDiff(added=added, modified=modified, deleted=deleted, commit_sha=commit_sha)

    def commit_all(self, message: str, *, as_human: bool, tag: str | None = None) -> str | None:
        """Stage all non-ignored changes and commit with human or agent Git identity."""
        author_name = HUMAN_GIT_NAME if as_human else AGENT_GIT_NAME
        author_email = HUMAN_GIT_EMAIL if as_human else AGENT_GIT_EMAIL

        _git(["add", "-A"], self.vault_dir)
        status = _git(["status", "--porcelain"], self.vault_dir)
        commit_sha: str | None = None
        if status.stdout.strip():
            commit = _git(
                ["commit", "--quiet", "-m", message],
                self.vault_dir,
                author_name=author_name,
                author_email=author_email,
            )
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit.stderr}")
        head = _git(["rev-parse", "HEAD"], self.vault_dir)
        if head.returncode == 0:
            commit_sha = head.stdout.strip()
        if tag:
            _git(["tag", "-f", tag], self.vault_dir)
        return commit_sha

    def read_mcp_trace(self) -> list[dict[str, Any]]:
        """Parse every JSONL event recorded by `sim.mcp_tap`."""
        if not self.trace_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in self.trace_path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
        return events

    def is_mcp_wired(self) -> bool:
        """Return True if `.mcp.json` points at this trial's shim."""
        mcp_file = self.vault_dir / FILE_MCP
        if not mcp_file.is_file():
            return False
        try:
            data = json.loads(mcp_file.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        cmd = data.get("mcpServers", {}).get("cadabby", {}).get("command")
        return isinstance(cmd, str) and cmd == str(self.shim_path.resolve())
