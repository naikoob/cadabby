"""Read-only environment, vault, and harness health diagnostics (`cadabby doctor`)."""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cadabby import __version__
from cadabby.cache import check_fts5_capability
from cadabby.constants import DIR_AGENTS, DIR_OBSIDIAN, FILE_MCP, FILE_OBSIDIAN_TEMPLATES
from cadabby.errors import EXIT_ENVIRONMENT, EXIT_OK
from cadabby.installer import (
    ENGINE_OWNED_SHIMS,
    _entry_vault,
    _is_cadabby_entry,
    _read_claude_config,
    _sync_skill_bundle,
    _sync_tree,
    get_assets_dir,
    get_repo_plugin_dir,
    legacy_antigravity_path,
    mcp_launch_argv,
)
from cadabby.vault import Vault, obsidian_template_dir

_STATUS_TAG = {"ok": "OK", "warning": "WARN", "error": "ERROR"}


@dataclass(frozen=True)
class DoctorCheck:
    """Single diagnostic result from `cadabby doctor` / `cadabby install --check`."""

    id: str
    scope: str
    status: str
    message: str
    fix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "scope": self.scope,
            "status": self.status,
            "message": self.message,
        }
        if self.fix is not None:
            payload["fix"] = self.fix
        return payload


@dataclass(frozen=True)
class DoctorReport:
    """Aggregated read-only diagnostic report."""

    version: str
    vault: str | None
    checks: tuple[DoctorCheck, ...]

    @property
    def ok(self) -> bool:
        return all(c.status != "error" for c in self.checks)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "ok": sum(1 for c in self.checks if c.status == "ok"),
            "warning": sum(1 for c in self.checks if c.status == "warning"),
            "error": sum(1 for c in self.checks if c.status == "error"),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "version": self.version,
            "vault": self.vault,
            "counts": self.counts,
            "checks": [c.to_dict() for c in self.checks],
        }

    def format_text(self) -> str:
        header = f"Cadabby Doctor (v{self.version})"
        if self.vault:
            header += f" — Vault: {self.vault}"
        else:
            header += " — Scope: global/runtime"
        lines = [header, ""]
        for check in self.checks:
            tag = _STATUS_TAG.get(check.status, check.status.upper())
            lines.append(f"[{tag:<5}] ({check.scope}) {check.id}: {check.message}")
            if check.fix:
                lines.append(f"        Fix: {check.fix}")
        counts = self.counts
        lines.append("")
        summary = f"Summary: {counts['ok']} ok, {counts['warning']} warning(s), {counts['error']} error(s)"
        lines.append(summary)
        return "\n".join(lines)


def _command_available(command: str) -> bool:
    """Return True if an MCP server command is executable/present on this machine."""
    if not command:
        return False
    if "/" in command or "\\" in command:
        return Path(command).is_file()
    return shutil.which(command) is not None


def _check_runtime() -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    try:
        check_fts5_capability()
    except RuntimeError as exc:
        checks.append(
            DoctorCheck(
                id="runtime_python_fts5",
                scope="runtime",
                status="error",
                message=str(exc),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="runtime_python_fts5",
                scope="runtime",
                status="ok",
                message=f"Python {sys.version.split()[0]} with SQLite FTS5 enabled",
            )
        )

    argv = mcp_launch_argv()
    if _command_available(argv[0]):
        checks.append(
            DoctorCheck(
                id="runtime_binary",
                scope="runtime",
                status="ok",
                message=f"MCP launcher executable ready: {argv[0]}",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="runtime_binary",
                scope="runtime",
                status="error",
                message=f"MCP launcher executable not found: {argv[0]}",
                fix="Reinstall Cadabby in a persistent environment (`uv tool install cadabby`)",
            )
        )
    return checks


def _check_vault(vault: Path) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    try:
        Vault(vault)
    except Exception as exc:  # noqa: BLE001 -- report any config parse/validation failure cleanly
        checks.append(
            DoctorCheck(
                id="vault_config",
                scope="vault",
                status="error",
                message=f"Failed to load .cadabby.json: {exc}",
            )
        )
        return checks

    tpl_settings = vault / DIR_OBSIDIAN / FILE_OBSIDIAN_TEMPLATES
    if tpl_settings.exists() or tpl_settings.is_symlink():
        tpl_dir = obsidian_template_dir(vault)
        if tpl_dir is None:
            checks.append(
                DoctorCheck(
                    id="vault_config",
                    scope="vault",
                    status="error",
                    message=f"{DIR_OBSIDIAN}/{FILE_OBSIDIAN_TEMPLATES} is invalid or points outside the vault",
                    fix=f"Fix or remove {tpl_settings}",
                )
            )
            return checks
        if not tpl_dir.is_dir():
            checks.append(
                DoctorCheck(
                    id="vault_config",
                    scope="vault",
                    status="warning",
                    message=f"Configured Obsidian template folder does not exist: {tpl_dir}",
                    fix=f"Create {tpl_dir} or run `cadabby init --obsidian-templates --vault {vault}`",
                )
            )
            return checks

    checks.append(
        DoctorCheck(
            id="vault_config",
            scope="vault",
            status="ok",
            message=".cadabby.json loaded cleanly",
        )
    )
    return checks


def _inspect_mcp_entry(
    entry: Any,
    *,
    check_id: str,
    scope: str,
    config_label: str,
    expected_vault: Path | None,
    is_workspace: bool,
    fix_cmd: str,
) -> DoctorCheck:
    if not _is_cadabby_entry(entry):
        return DoctorCheck(
            id=check_id,
            scope=scope,
            status="warning",
            message=f"{config_label} defines a non-Cadabby `mcpServers.cadabby` entry",
            fix=f"Review {config_label} or overwrite with `{fix_cmd} --force`",
        )

    cmd = str(entry.get("command", ""))
    if not _command_available(cmd):
        return DoctorCheck(
            id=check_id,
            scope=scope,
            status="error",
            message=f"{config_label} points to missing executable '{cmd}'",
            fix=fix_cmd,
        )

    recorded_vault = _entry_vault(entry)
    if is_workspace and expected_vault is not None:
        resolved = str(expected_vault.resolve())
        if recorded_vault != resolved:
            return DoctorCheck(
                id=check_id,
                scope=scope,
                status="error",
                message=f"{config_label} points to stale/foreign vault path {recorded_vault!r} (expected {resolved!r})",
                fix=fix_cmd,
            )
    elif not is_workspace and recorded_vault is not None:
        recorded_path = Path(recorded_vault)
        if not recorded_path.is_dir():
            return DoctorCheck(
                id=check_id,
                scope=scope,
                status="error",
                message=f"{config_label} is bound to missing vault {recorded_vault!r}",
                fix=fix_cmd,
            )
        if expected_vault is not None and recorded_path.resolve() != expected_vault.resolve():
            return DoctorCheck(
                id=check_id,
                scope=scope,
                status="warning",
                message=f"{config_label} is bound to another vault ({recorded_vault}); multi-vault sessions will hit that vault",
                fix="cadabby install --global",
            )

    return DoctorCheck(
        id=check_id,
        scope=scope,
        status="ok",
        message=f"{config_label} is valid ({cmd})",
    )


def _check_workspace_claude(vault: Path) -> DoctorCheck:
    mcp_file = vault / FILE_MCP
    fix_cmd = f"cadabby install --claude --vault {vault}"
    if mcp_file.is_dir():
        return DoctorCheck(
            id="workspace_claude_mcp",
            scope="workspace",
            status="error",
            message=f"{mcp_file} is a directory; expected JSON file",
            fix=f"Remove the directory at {mcp_file} and run `{fix_cmd}`",
        )
    if not mcp_file.exists():
        return DoctorCheck(
            id="workspace_claude_mcp",
            scope="workspace",
            status="warning",
            message=f"Missing workspace {FILE_MCP}",
            fix=fix_cmd,
        )
    cfg_data, _, err, _ = _read_claude_config(mcp_file)
    if err is not None or cfg_data is None:
        return DoctorCheck(
            id="workspace_claude_mcp",
            scope="workspace",
            status="error",
            message=err or f"Unparseable {FILE_MCP}",
            fix=f"Repair JSON in {mcp_file}",
        )
    mcp_servers = cfg_data.get("mcpServers", {})
    if "cadabby" not in mcp_servers:
        return DoctorCheck(
            id="workspace_claude_mcp",
            scope="workspace",
            status="warning",
            message=f"{FILE_MCP} has no 'cadabby' server entry",
            fix=fix_cmd,
        )
    return _inspect_mcp_entry(
        mcp_servers["cadabby"],
        check_id="workspace_claude_mcp",
        scope="workspace",
        config_label=FILE_MCP,
        expected_vault=vault,
        is_workspace=True,
        fix_cmd=fix_cmd,
    )


def _check_workspace_antigravity(vault: Path) -> DoctorCheck:
    plugin_dir = vault / DIR_AGENTS / "plugins" / "cadabby"
    fix_cmd = f"cadabby install --antigravity --vault {vault}"
    if plugin_dir.is_symlink() and not plugin_dir.exists():
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="error",
            message=f"Broken symlink at {plugin_dir}",
            fix=f"{fix_cmd} --force",
        )
    if not plugin_dir.exists():
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="warning",
            message="Workspace Antigravity plugin is not installed",
            fix=fix_cmd,
        )
    if not plugin_dir.is_dir():
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="error",
            message=f"{plugin_dir} is not a directory",
            fix=fix_cmd,
        )

    mcp_file = plugin_dir / "mcp_config.json"
    if not mcp_file.is_file():
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="error",
            message=f"Missing mcp_config.json in {plugin_dir}",
            fix=fix_cmd,
        )
    cfg_data, _, err, _ = _read_claude_config(mcp_file)
    if err is not None or cfg_data is None:
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="error",
            message=err or f"Unparseable {mcp_file}",
            fix=f"Repair JSON in {mcp_file}",
        )
    mcp_servers = cfg_data.get("mcpServers", {})
    if "cadabby" not in mcp_servers:
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="error",
            message=f"{mcp_file} has no 'cadabby' server entry",
            fix=fix_cmd,
        )
    mcp_check = _inspect_mcp_entry(
        mcp_servers["cadabby"],
        check_id="workspace_antigravity_plugin",
        scope="workspace",
        config_label=".agents/plugins/cadabby/mcp_config.json",
        expected_vault=vault,
        is_workspace=True,
        fix_cmd=fix_cmd,
    )
    if mcp_check.status != "ok":
        return mcp_check

    drifted = _sync_tree(
        get_repo_plugin_dir(),
        plugin_dir,
        dry_run=True,
        skip=frozenset({"mcp_config.json"}),
        within=vault,
    )
    if drifted:
        return DoctorCheck(
            id="workspace_antigravity_plugin",
            scope="workspace",
            status="warning",
            message=f"Workspace Antigravity plugin differs from Cadabby v{__version__} ({len(drifted)} file(s))",
            fix=fix_cmd,
        )
    return mcp_check


def _check_workspace_shims(vault: Path) -> DoctorCheck:
    assets = get_assets_dir()
    drifted: list[str] = []
    for subdir, rel_dest in ENGINE_OWNED_SHIMS:
        src_root = assets / subdir
        if src_root.is_dir():
            drifted.extend(
                f"{rel_dest}/{rel}"
                for rel in _sync_tree(src_root, vault / rel_dest, dry_run=True, within=vault)
            )
    if drifted:
        return DoctorCheck(
            id="workspace_shims",
            scope="workspace",
            status="warning",
            message=f"{len(drifted)} engine-owned shim(s) differ from Cadabby v{__version__}: {', '.join(drifted)}",
            fix=f"cadabby install --all --vault {vault}",
        )
    return DoctorCheck(
        id="workspace_shims",
        scope="workspace",
        status="ok",
        message="Workspace shims (.claude/commands, .agents/skills) match running version",
    )


def _check_workspace_skill(vault: Path) -> list[DoctorCheck]:
    skill_dir = vault / DIR_AGENTS / "skills" / "cadabby-wiki"
    if not skill_dir.exists() and not skill_dir.is_symlink():
        return []
    fix_cmd = f"cadabby install --skill --vault {vault}"
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        return [
            DoctorCheck(
                id="workspace_skill",
                scope="workspace",
                status="warning",
                message=f"Standalone skill at {skill_dir} is a symlink or non-directory",
                fix=f"{fix_cmd} --force",
            )
        ]
    drifted = _sync_skill_bundle(skill_dir, get_assets_dir(), dry_run=True, within=vault)
    if drifted:
        return [
            DoctorCheck(
                id="workspace_skill",
                scope="workspace",
                status="warning",
                message=f"Standalone skill cadabby-wiki differs from v{__version__} ({len(drifted)} file(s))",
                fix=fix_cmd,
            )
        ]
    return [
        DoctorCheck(
            id="workspace_skill",
            scope="workspace",
            status="ok",
            message="Workspace standalone skill cadabby-wiki is up to date",
        )
    ]


def _check_workspace(vault: Path) -> list[DoctorCheck]:
    checks = [
        _check_workspace_claude(vault),
        _check_workspace_antigravity(vault),
        _check_workspace_shims(vault),
    ]
    checks.extend(_check_workspace_skill(vault))
    return checks


def _check_global_antigravity(active_vault: Path | None, *, home: Path) -> DoctorCheck:
    plugin_dir = home / ".gemini" / "config" / "plugins" / "cadabby"
    fix_cmd = "cadabby install --antigravity --global"
    if plugin_dir.is_symlink():
        if not plugin_dir.exists():
            return DoctorCheck(
                id="global_antigravity_plugin",
                scope="global",
                status="error",
                message=f"Broken global plugin symlink at {plugin_dir}",
                fix=f"{fix_cmd} --force",
            )
        target = plugin_dir.resolve()
        repo_plugin = get_repo_plugin_dir().resolve()
        if target != repo_plugin:
            return DoctorCheck(
                id="global_antigravity_plugin",
                scope="global",
                status="warning",
                message=f"Global plugin symlink points to {target} (expected {repo_plugin})",
                fix=f"{fix_cmd} --force",
            )
        return DoctorCheck(
            id="global_antigravity_plugin",
            scope="global",
            status="ok",
            message=f"Global Antigravity plugin linked: {plugin_dir} -> {target}",
        )
    if not plugin_dir.exists():
        return DoctorCheck(
            id="global_antigravity_plugin",
            scope="global",
            status="ok",
            message=f"No global Antigravity plugin at {plugin_dir} (optional)",
        )
    mcp_file = plugin_dir / "mcp_config.json"
    if not mcp_file.is_file():
        return DoctorCheck(
            id="global_antigravity_plugin",
            scope="global",
            status="warning",
            message=f"Global plugin directory at {plugin_dir} has no mcp_config.json",
            fix=f"{fix_cmd} --force",
        )
    cfg_data, _, err, _ = _read_claude_config(mcp_file)
    if err is not None or cfg_data is None:
        return DoctorCheck(
            id="global_antigravity_plugin",
            scope="global",
            status="error",
            message=err or f"Unparseable {mcp_file}",
            fix=f"Repair JSON in {mcp_file}",
        )
    mcp_servers = cfg_data.get("mcpServers", {})
    if "cadabby" not in mcp_servers:
        return DoctorCheck(
            id="global_antigravity_plugin",
            scope="global",
            status="warning",
            message=f"{mcp_file} has no 'cadabby' server entry",
            fix=fix_cmd,
        )
    return _inspect_mcp_entry(
        mcp_servers["cadabby"],
        check_id="global_antigravity_plugin",
        scope="global",
        config_label=str(mcp_file),
        expected_vault=active_vault,
        is_workspace=False,
        fix_cmd=fix_cmd,
    )


def _check_global_legacy_antigravity(*, home: Path) -> list[DoctorCheck]:
    legacy_dir = legacy_antigravity_path(home)
    if not legacy_dir.exists() and not legacy_dir.is_symlink():
        return []
    current_dir = home / ".gemini" / "config" / "plugins" / "cadabby"
    return [
        DoctorCheck(
            id="global_antigravity_legacy",
            scope="global",
            status="warning",
            message=f"Legacy Antigravity plugin found at {legacy_dir}; current installs use {current_dir}",
            fix=f"cadabby install --antigravity --global && cadabby install --antigravity --uninstall --path {legacy_dir}",
        )
    ]


def _check_global_claude(active_vault: Path | None, *, home: Path) -> DoctorCheck:
    claude_cfg = home / ".claude.json"
    fix_cmd = "cadabby install --claude --global"
    if claude_cfg.is_dir():
        return DoctorCheck(
            id="global_claude_mcp",
            scope="global",
            status="error",
            message=f"{claude_cfg} is a directory; expected JSON file",
        )
    if not claude_cfg.exists():
        return DoctorCheck(
            id="global_claude_mcp",
            scope="global",
            status="ok",
            message=f"No global Claude config at {claude_cfg} (optional)",
        )
    cfg_data, _, err, _ = _read_claude_config(claude_cfg)
    if err is not None or cfg_data is None:
        return DoctorCheck(
            id="global_claude_mcp",
            scope="global",
            status="error",
            message=err or f"Unparseable {claude_cfg}",
            fix=f"Repair JSON in {claude_cfg}",
        )
    mcp_servers = cfg_data.get("mcpServers", {})
    if "cadabby" not in mcp_servers:
        return DoctorCheck(
            id="global_claude_mcp",
            scope="global",
            status="ok",
            message=f"No global 'cadabby' entry in {claude_cfg} (optional)",
        )
    return _inspect_mcp_entry(
        mcp_servers["cadabby"],
        check_id="global_claude_mcp",
        scope="global",
        config_label=str(claude_cfg),
        expected_vault=active_vault,
        is_workspace=False,
        fix_cmd=fix_cmd,
    )


def _check_global_skill(*, home: Path) -> list[DoctorCheck]:
    skill_dir = home / DIR_AGENTS / "skills" / "cadabby-wiki"
    if not skill_dir.exists() and not skill_dir.is_symlink():
        return []
    fix_cmd = "cadabby install --skill --global"
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        return [
            DoctorCheck(
                id="global_skill",
                scope="global",
                status="warning",
                message=f"Global standalone skill at {skill_dir} is a symlink or non-directory",
                fix=f"{fix_cmd} --force",
            )
        ]
    drifted = _sync_skill_bundle(skill_dir, get_assets_dir(), dry_run=True, within=skill_dir)
    if drifted:
        return [
            DoctorCheck(
                id="global_skill",
                scope="global",
                status="warning",
                message=f"Global standalone skill cadabby-wiki differs from v{__version__} ({len(drifted)} file(s))",
                fix=fix_cmd,
            )
        ]
    return [
        DoctorCheck(
            id="global_skill",
            scope="global",
            status="ok",
            message=f"Global standalone skill cadabby-wiki is up to date ({skill_dir})",
        )
    ]


def diagnose_environment(
    vault_path: Path | str | None = None,
    *,
    is_global: bool = False,
    home: Path | None = None,
) -> DoctorReport:
    """Run read-only checks on runtime, vault config, and workspace/global harness bindings."""
    user_home = (home or Path.home()).resolve()
    resolved_vault = Path(vault_path).resolve() if (vault_path is not None and not is_global) else None

    checks: list[DoctorCheck] = []
    checks.extend(_check_runtime())
    if resolved_vault is not None:
        checks.extend(_check_vault(resolved_vault))
        checks.extend(_check_workspace(resolved_vault))

    checks.append(_check_global_antigravity(resolved_vault, home=user_home))
    checks.extend(_check_global_legacy_antigravity(home=user_home))
    checks.append(_check_global_claude(resolved_vault, home=user_home))
    checks.extend(_check_global_skill(home=user_home))

    return DoctorReport(
        version=__version__,
        vault=str(resolved_vault) if resolved_vault is not None else None,
        checks=tuple(checks),
    )


def run_doctor(
    vault_path: Path | str | None = None,
    *,
    is_global: bool = False,
    as_json: bool = False,
    home: Path | None = None,
) -> int:
    """Execute diagnostics, print human or JSON output, and return exit code (0 or 3)."""
    report = diagnose_environment(vault_path, is_global=is_global, home=home)
    if as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_text())
    return EXIT_OK if report.ok else EXIT_ENVIRONMENT
