"""Host preflight checks: harness binary availability and global contamination detection.

Vault-scoped simulations must not silently succeed because the developer ran
`cadabby install --global` on their host machine. This module detects active
global Cadabby plugin, MCP, and standalone skill registrations before a run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

CmdRunner = Callable[[list[str]], tuple[int, str]]


@dataclass(frozen=True)
class ContaminationFinding:
    """One host-global Cadabby registration that could contaminate a vault-scoped run."""

    harness: str
    location: str
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    """Aggregated preflight status for a requested set of harnesses."""

    binaries: dict[str, str | None] = field(default_factory=dict)
    contaminations: tuple[ContaminationFinding, ...] = ()

    @property
    def missing_binaries(self) -> list[str]:
        return [name for name, path in self.binaries.items() if path is None]

    def is_ready(self, *, allow_global_contamination: bool = False) -> bool:
        if self.missing_binaries:
            return False
        return allow_global_contamination or not self.contaminations


def _default_cmd_runner(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        return proc.returncode, (proc.stdout or "") + "\n" + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def check_harness_binaries(harnesses: Sequence[str]) -> dict[str, str | None]:
    """Resolve CLI executable paths for each requested harness (`agy`, `claude`)."""
    return {name: shutil.which(name) for name in harnesses}


def _check_claude_global(home: Path) -> list[ContaminationFinding]:
    findings: list[ContaminationFinding] = []
    claude_json = home / ".claude.json"
    if claude_json.is_file():
        try:
            data = json.loads(claude_json.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and "cadabby" in servers:
                findings.append(
                    ContaminationFinding(
                        harness="claude",
                        location=str(claude_json),
                        detail="Global mcpServers.cadabby entry found in ~/.claude.json",
                    )
                )
    claude_skill = home / ".claude" / "skills" / "cadabby-wiki"
    if claude_skill.exists():
        findings.append(
            ContaminationFinding(
                harness="claude",
                location=str(claude_skill),
                detail="Global Claude skill cadabby-wiki installed",
            )
        )
    return findings


def _check_agy_global(home: Path, agy_bin: str | None, runner: CmdRunner) -> list[ContaminationFinding]:
    findings: list[ContaminationFinding] = []
    for plugin_dir in _agy_plugin_dirs(home, "cadabby"):
        if plugin_dir.exists() or plugin_dir.is_symlink():
            findings.append(
                ContaminationFinding(
                    harness="agy",
                    location=str(plugin_dir),
                    detail="Global Antigravity cadabby plugin directory exists",
                )
            )

    if agy_bin:
        rc, out = runner([agy_bin, "plugin", "list"])
        if rc == 0 and _agy_plugin_listed(out, "cadabby"):
            findings.append(
                ContaminationFinding(
                    harness="agy",
                    location="agy plugin list",
                    detail="Global Antigravity plugin 'cadabby' is registered in `agy plugin list`",
                )
            )
        rc_mcp, out_mcp = runner([agy_bin, "mcp", "list"])
        if rc_mcp == 0 and any("cadabby" in line.lower() for line in out_mcp.splitlines()):
            findings.append(
                ContaminationFinding(
                    harness="agy",
                    location="agy mcp list",
                    detail="Global MCP server 'cadabby' is registered in `agy mcp list`",
                )
            )
    return findings


def _agy_plugin_dirs(home: Path, name: str) -> tuple[Path, ...]:
    """Both locations Antigravity loads user plugins from (legacy and current config root)."""
    return (
        home / ".gemini" / "antigravity" / "plugins" / name,
        home / ".gemini" / "config" / "plugins" / name,
    )


def _agy_plugin_listed(out: str, name: str) -> bool:
    return any(line.strip().startswith(f"- {name}") or f"{name} (" in line for line in out.splitlines())


def _check_extra_skills(
    harnesses: Sequence[str],
    home: Path,
    names: Sequence[str],
    agy_bin: str | None,
    runner: CmdRunner,
) -> list[ContaminationFinding]:
    """Global installs of add-on pack skills that would mask the vault-scoped copy under test."""
    findings: list[ContaminationFinding] = []
    agy_plugins_out: str | None = None
    for name in dict.fromkeys(n for n in names if n):
        if "claude" in harnesses:
            claude_skill = home / ".claude" / "skills" / name
            if claude_skill.exists() or claude_skill.is_symlink():
                findings.append(
                    ContaminationFinding(harness="claude", location=str(claude_skill), detail=f"Global Claude skill {name} installed")
                )
        if "agy" in harnesses:
            for plugin_dir in _agy_plugin_dirs(home, name):
                if plugin_dir.exists() or plugin_dir.is_symlink():
                    findings.append(
                        ContaminationFinding(
                            harness="agy", location=str(plugin_dir), detail=f"Global Antigravity plugin directory {name} exists"
                        )
                    )
            if agy_bin:
                if agy_plugins_out is None:
                    rc, out = runner([agy_bin, "plugin", "list"])
                    agy_plugins_out = out if rc == 0 else ""
                if _agy_plugin_listed(agy_plugins_out, name):
                    findings.append(
                        ContaminationFinding(
                            harness="agy",
                            location="agy plugin list",
                            detail=f"Global Antigravity plugin '{name}' is registered in `agy plugin list`",
                        )
                    )
        shared_skill = home / ".agents" / "skills" / name
        if shared_skill.exists() or shared_skill.is_symlink():
            findings.append(
                ContaminationFinding(
                    harness="all", location=str(shared_skill), detail=f"Global standalone skill ~/.agents/skills/{name} exists"
                )
            )
    return findings


def check_global_contamination(
    harnesses: Sequence[str],
    *,
    home: Path | None = None,
    binaries: dict[str, str | None] | None = None,
    runner: CmdRunner | None = None,
    extra_skill_names: Sequence[str] = (),
) -> list[ContaminationFinding]:
    """Inspect user-level configs for global Cadabby installs that affect `harnesses`.

    `extra_skill_names` adds add-on pack skills (e.g. `cadabby-engineering`), derived
    from scenario `packs`, so a host-global copy cannot mask the pack under test.
    """
    user_home = (home or Path.home()).resolve()
    bins = binaries if binaries is not None else check_harness_binaries(harnesses)
    run_cmd = runner or _default_cmd_runner
    findings: list[ContaminationFinding] = []

    if "agy" in harnesses:
        findings.extend(_check_agy_global(user_home, bins.get("agy"), run_cmd))
    if "claude" in harnesses:
        findings.extend(_check_claude_global(user_home))

    shared_skill = user_home / ".agents" / "skills" / "cadabby-wiki"
    if shared_skill.exists() or shared_skill.is_symlink():
        findings.append(
            ContaminationFinding(
                harness="all",
                location=str(shared_skill),
                detail="Global standalone skill ~/.agents/skills/cadabby-wiki exists",
            )
        )
    findings.extend(_check_extra_skills(harnesses, user_home, extra_skill_names, bins.get("agy"), run_cmd))
    return findings


def run_preflight(
    harnesses: Sequence[str],
    *,
    home: Path | None = None,
    runner: CmdRunner | None = None,
    extra_skill_names: Sequence[str] = (),
) -> PreflightReport:
    """Run binary resolution and global contamination checks."""
    bins = check_harness_binaries(harnesses)
    contaminations = tuple(
        check_global_contamination(harnesses, home=home, binaries=bins, runner=runner, extra_skill_names=extra_skill_names)
    )
    return PreflightReport(binaries=bins, contaminations=contaminations)
