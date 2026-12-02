"""Unit tests for cadabby.installer (§7.6, §10 AC 18)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from cadabby.installer import (
    _entry_vault,
    _is_cadabby_entry,
    default_antigravity_path,
    default_claude_path,
    default_skill_path,
    get_assets_dir,
    install_antigravity,
    install_claude,
    install_skill,
    make_mcp_server_entry,
    mcp_launch_argv,
    run_install,
    uninstall_antigravity,
    uninstall_claude,
    uninstall_skill,
)
from tests.helpers import temp_dir  # importing helpers also scrubs CADABBY_VAULT (T1)


class TestInstaller(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = temp_dir(self)
        self.root = self.tmp_dir

    def test_claude_install_and_idempotency_ac18(self):
        claude_cfg = self.root / ".claude.json"
        # Seed an existing config with user-defined keys
        initial_cfg = {
            "mcpServers": {
                "weather": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-weather"]}
            },
            "userPreference": "dark_mode",
        }
        claude_cfg.write_text(json.dumps(initial_cfg, indent=2) + "\n", "utf-8")

        # 1. First install
        ok, msg = install_claude(dest_path=claude_cfg)
        self.assertTrue(ok)
        self.assertIn("Registered Cadabby MCP server", msg)

        # Verify merge preserved user keys
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(data["userPreference"], "dark_mode")
        self.assertIn("weather", data["mcpServers"])
        self.assertEqual(data["mcpServers"]["cadabby"], make_mcp_server_entry(None))

        first_content = claude_cfg.read_text("utf-8")

        # 2. Second install: must be a no-op changing 0 bytes
        ok, msg = install_claude(dest_path=claude_cfg)
        self.assertTrue(ok)
        self.assertIn("unchanged", msg)
        second_content = claude_cfg.read_text("utf-8")
        self.assertEqual(first_content, second_content)

        # 3. Uninstall: must restore pre-install config exactly
        ok, msg = uninstall_claude(dest_path=claude_cfg)
        self.assertTrue(ok)
        restored_data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(restored_data, initial_cfg)
        self.assertNotIn("cadabby", restored_data.get("mcpServers", {}))

    def test_claude_install_dry_run_writes_nothing(self):
        claude_cfg = self.root / "dry-run.json"
        claude_cfg.write_text('{"mcpServers": {}}\n', "utf-8")
        before_bytes = claude_cfg.read_bytes()

        ok, msg = install_claude(dest_path=claude_cfg, dry_run=True)
        self.assertTrue(ok)
        self.assertIn("[dry-run]", msg)
        self.assertEqual(claude_cfg.read_bytes(), before_bytes)

    def test_claude_install_conflict_without_force(self):
        claude_cfg = self.root / "conflict.json"
        conflict_cfg = {
            "mcpServers": {
                "cadabby": {"command": "other-binary", "args": ["custom"]}
            }
        }
        claude_cfg.write_text(json.dumps(conflict_cfg, indent=2) + "\n", "utf-8")

        # Refuses to overwrite without force
        ok, msg = install_claude(dest_path=claude_cfg, force=False)
        self.assertFalse(ok)
        self.assertIn("Conflict", msg)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(data["mcpServers"]["cadabby"]["command"], "other-binary")

        # Overwrites with force
        ok, msg = install_claude(dest_path=claude_cfg, force=True)
        self.assertTrue(ok)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(data["mcpServers"]["cadabby"], make_mcp_server_entry(None))

    def test_antigravity_install_and_uninstall(self):
        plugin_dest = self.root / "antigravity" / "plugins" / "cadabby"

        # 1. Install
        ok, msg = install_antigravity(dest_path=plugin_dest)
        self.assertTrue(ok)
        self.assertTrue(plugin_dest.exists())
        self.assertTrue((plugin_dest / "plugin.json").exists())

        # 2. Second install: idempotent
        ok, msg = install_antigravity(dest_path=plugin_dest)
        self.assertTrue(ok)
        self.assertIn("unchanged", msg)

        # 3. Uninstall
        ok, msg = uninstall_antigravity(dest_path=plugin_dest)
        self.assertTrue(ok)
        self.assertFalse(plugin_dest.exists())

    def test_force_and_uninstall_never_delete_a_non_cadabby_directory(self):
        """§7.6, §10 C22: --force overwrites a Cadabby plugin; it never rmtrees an arbitrary --path."""
        precious = self.root / "precious"
        precious.mkdir()
        thesis = precious / "thesis.txt"
        thesis.write_bytes(b"years of work\n")
        vault = self.root / "some-vault"

        attempts = {
            "unbound --force": lambda dry: install_antigravity(dest_path=precious, force=True, dry_run=dry),
            "bound --force": lambda dry: install_antigravity(dest_path=precious, vault_path=vault, force=True, dry_run=dry),
            "uninstall": lambda dry: uninstall_antigravity(dest_path=precious, dry_run=dry),
        }
        for label, attempt in attempts.items():
            for dry in (True, False):
                with self.subTest(attempt=label, dry_run=dry):
                    ok, msg = attempt(dry)
                    self.assertFalse(ok, msg)
                    self.assertIn("not a Cadabby plugin directory", msg)
                    self.assertFalse(precious.is_symlink())
                    self.assertEqual(sorted(p.name for p in precious.iterdir()), ["thesis.txt"])
                    self.assertEqual(thesis.read_bytes(), b"years of work\n")

        # A real plugin copy and an empty directory are still replaceable and removable.
        empty = self.root / "empty-plugin-dir"
        empty.mkdir()
        ok, _ = install_antigravity(dest_path=empty, vault_path=vault, force=True)
        self.assertTrue(ok)
        ok, _ = uninstall_antigravity(dest_path=empty)
        self.assertTrue(ok)
        self.assertFalse(empty.exists())

    def test_claude_uninstall_leaves_a_foreign_entry_without_force(self):
        """§7.6, §10 C22: --uninstall removes only what install added; a foreign entry needs --force."""
        cfg = self.root / "foreign.json"
        original = json.dumps(
            {"mcpServers": {"cadabby": {"command": "/opt/mytools/run-my-own-cadabby-fork.sh", "args": ["serve"]}}},
            indent=2,
        ) + "\n"
        cfg.write_text(original, "utf-8")
        ok, msg = uninstall_claude(dest_path=cfg)
        self.assertFalse(ok)
        self.assertIn("not written by Cadabby", msg)
        self.assertEqual(cfg.read_text("utf-8"), original)
        self.assertEqual(run_install(claude=True, uninstall=True, dest_path=cfg, force=True), 0)
        self.assertNotIn("cadabby", json.loads(cfg.read_text("utf-8"))["mcpServers"])

    def test_claude_install_preserves_style_and_non_ascii(self):
        """§7.6, §10 C22: a merge changes only the cadabby entry -- indent, raw non-ASCII and newline stay."""
        projects = {"/home/u/café": {"allowedTools": [], "n": 1.5}}
        for label, dump in (
            ("4-space, newline", lambda d: json.dumps(d, indent=4, ensure_ascii=False) + "\n"),
            ("tab, no newline", lambda d: json.dumps(d, indent="\t", ensure_ascii=False)),
            ("compact", lambda d: json.dumps(d, separators=(",", ":"), ensure_ascii=False)),
        ):
            with self.subTest(style=label):
                cfg = self.root / f"style-{label.split(',')[0]}.json"
                cfg.write_text(dump({"projects": projects, "mcpServers": {}}), "utf-8")
                ok, _ = install_claude(dest_path=cfg)
                self.assertTrue(ok)
                expected = {"projects": projects, "mcpServers": {"cadabby": make_mcp_server_entry(None)}}
                self.assertEqual(cfg.read_text("utf-8"), dump(expected))
                self.assertIn("café", cfg.read_text("utf-8"))

    def test_claude_install_refuses_a_concurrent_rewrite(self):
        """§7.6, §8, §10 C22: if Claude Code rewrites the file mid-install, its bytes survive and the install is a retryable conflict."""
        from unittest import mock

        import cadabby.installer as installer
        from cadabby.fsutil import VaultConflictError

        cfg = self.root / "busy.json"
        cfg.write_text('{\n  "mcpServers": {}\n}\n', "utf-8")
        concurrent = '{\n  "mcpServers": {},\n  "lastSession": "written by Claude Code"\n}\n'
        real_dump = installer._dump_json_like

        def dump_while_claude_writes(data, original=""):
            cfg.write_text(concurrent, "utf-8")  # Claude Code saves between our read and our write
            return real_dump(data, original)

        with mock.patch.object(installer, "_dump_json_like", dump_while_claude_writes):
            with self.assertRaises(VaultConflictError):
                install_claude(dest_path=cfg)
        self.assertEqual(cfg.read_text("utf-8"), concurrent)

    def test_run_install_all_and_uninstall(self):
        claude_cfg = self.root / "run_all.json"
        claude_cfg.write_text('{"existing": true}\n', "utf-8")

        # Install --claude
        ret = run_install(claude=True, dest_path=claude_cfg)
        self.assertEqual(ret, 0)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertIn("cadabby", data["mcpServers"])

        # Uninstall --claude
        ret = run_install(claude=True, uninstall=True, dest_path=claude_cfg)
        self.assertEqual(ret, 0)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertNotIn("cadabby", data.get("mcpServers", {}))
        self.assertTrue(data.get("existing"))

    def test_make_mcp_server_entry(self):
        command, *base_args = mcp_launch_argv()

        # Without vault
        entry = make_mcp_server_entry(None)
        self.assertEqual(entry, {"command": command, "args": base_args})

        # With vault
        vault_dir = self.root / "my-vault"
        entry_vault = make_mcp_server_entry(vault_dir)
        self.assertEqual(
            entry_vault,
            {
                "command": command,
                "args": [*base_args, "--vault", str(vault_dir.resolve())],
            },
        )

    def test_mcp_launch_argv_never_emits_bare_python(self):
        # A harness resolves the command from its own PATH, so a bare "python3"
        # would miss any isolated install (pipx, uv tool, venv).
        argv = mcp_launch_argv()
        self.assertTrue(Path(argv[0]).is_absolute(), f"not an absolute path: {argv[0]}")
        self.assertTrue(Path(argv[0]).exists())
        self.assertNotIn(argv[0], ("python", "python3"))
        self.assertEqual(argv[-1], "mcp")

    def test_claude_install_vault_path(self):
        claude_cfg = self.root / "claude_vault.json"
        vault1 = self.root / "vault-one"
        vault2 = self.root / "vault-two"

        # 1. Install bound to vault1
        ok, msg = install_claude(dest_path=claude_cfg, vault_path=vault1)
        self.assertTrue(ok)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(
            data["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault1.resolve())],
        )

        # 2. Idempotent install with same vault
        ok, msg = install_claude(dest_path=claude_cfg, vault_path=vault1)
        self.assertTrue(ok)
        self.assertIn("unchanged", msg)

        # 3. Conflict when pointing to vault2 without force
        ok, msg = install_claude(dest_path=claude_cfg, vault_path=vault2, force=False)
        self.assertFalse(ok)
        self.assertIn("Conflict", msg)

        # 4. Overwrite when force=True
        ok, msg = install_claude(dest_path=claude_cfg, vault_path=vault2, force=True)
        self.assertTrue(ok)
        data = json.loads(claude_cfg.read_text("utf-8"))
        self.assertEqual(
            data["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault2.resolve())],
        )

    def test_antigravity_install_vault_path(self):
        plugin_dest = self.root / "antigravity" / "plugins" / "cadabby"
        vault1 = self.root / "ag-vault-1"
        vault2 = self.root / "ag-vault-2"

        # 1. Install bound to vault1 (copies repo plugin and writes mcp_config.json)
        ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault1)
        self.assertTrue(ok)
        self.assertTrue(plugin_dest.exists())
        self.assertFalse(plugin_dest.is_symlink())
        mcp_cfg = json.loads((plugin_dest / "mcp_config.json").read_text("utf-8"))
        self.assertEqual(
            mcp_cfg["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault1.resolve())],
        )

        # 2. Idempotent install with same vault
        ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault1)
        self.assertTrue(ok)
        self.assertIn("unchanged", msg)

        # 3. Conflict when installing for vault2 without force
        ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault2, force=False)
        self.assertFalse(ok)
        self.assertIn("Conflict", msg)

        # 4. Overwrite with force
        ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault2, force=True)
        self.assertTrue(ok)
        mcp_cfg = json.loads((plugin_dest / "mcp_config.json").read_text("utf-8"))
        self.assertEqual(
            mcp_cfg["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault2.resolve())],
        )

    def test_antigravity_refuses_unparseable_mcp_config_bytes_unchanged(self):
        """C22: an existing mcp_config.json that does not parse is refused, not overwritten."""
        plugin_dest = self.root / "antigravity" / "plugins" / "cadabby"
        vault = self.root / "ag-vault"
        ok, _ = install_antigravity(dest_path=plugin_dest, vault_path=vault)
        self.assertTrue(ok)

        mcp_file = plugin_dest / "mcp_config.json"
        for broken in (b'{"mcpServers": {"other": ', b'["not", "an", "object"]'):
            with self.subTest(content=broken):
                mcp_file.write_bytes(broken)
                ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault, force=True)
                self.assertFalse(ok)
                self.assertIn("Aborting", msg)
                self.assertEqual(mcp_file.read_bytes(), broken)

    def test_antigravity_replace_symlink_with_vault_bound(self):
        plugin_dest = self.root / "antigravity_symlink" / "cadabby"
        # First install unbound (symlink)
        ok, _ = install_antigravity(dest_path=plugin_dest)
        self.assertTrue(ok)
        if plugin_dest.is_symlink():
            vault = self.root / "bound-vault"
            # Without force: conflict
            ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault, force=False)
            self.assertFalse(ok)
            self.assertIn("Conflict", msg)

            # With force: replaces symlink with copy and writes mcp_config.json
            ok, msg = install_antigravity(dest_path=plugin_dest, vault_path=vault, force=True)
            self.assertTrue(ok)
            self.assertFalse(plugin_dest.is_symlink())
            mcp_cfg = json.loads((plugin_dest / "mcp_config.json").read_text("utf-8"))
            self.assertEqual(
                mcp_cfg["mcpServers"]["cadabby"]["args"],
                [*mcp_launch_argv()[1:], "--vault", str(vault.resolve())],
            )

    def test_default_paths_workspace_and_global(self):
        vault = self.root / "path-vault"
        # Claude paths
        self.assertEqual(default_claude_path(None, is_global=False), Path.home() / ".claude.json")
        self.assertEqual(default_claude_path(vault, is_global=False), vault.resolve() / ".mcp.json")
        self.assertEqual(default_claude_path(vault, is_global=True), Path.home() / ".claude.json")

        # Antigravity paths
        self.assertEqual(
            default_antigravity_path(None, is_global=False),
            Path.home() / ".gemini" / "config" / "plugins" / "cadabby",
        )
        self.assertEqual(
            default_antigravity_path(vault, is_global=False),
            vault.resolve() / ".agents" / "plugins" / "cadabby",
        )
        self.assertEqual(
            default_antigravity_path(vault, is_global=True),
            Path.home() / ".gemini" / "config" / "plugins" / "cadabby",
        )

    def test_workspace_install_defaults(self):
        vault = self.root / "ws-defaults-vault"
        vault.mkdir(parents=True, exist_ok=True)

        # Run install targeting all harnesses in workspace mode (default)
        ret = run_install(all_targets=True, vault_path=vault, is_global=False)
        self.assertEqual(ret, 0)

        # Check Claude workspace config
        claude_mcp = vault / ".mcp.json"
        self.assertTrue(claude_mcp.exists())
        claude_data = json.loads(claude_mcp.read_text("utf-8"))
        self.assertEqual(
            claude_data["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault.resolve())],
        )

        # Check Antigravity workspace plugin
        ag_plugin = vault / ".agents" / "plugins" / "cadabby"
        self.assertTrue(ag_plugin.exists())
        ag_cfg = json.loads((ag_plugin / "mcp_config.json").read_text("utf-8"))
        self.assertEqual(
            ag_cfg["mcpServers"]["cadabby"]["args"],
            [*mcp_launch_argv()[1:], "--vault", str(vault.resolve())],
        )

        # Uninstall in workspace mode
        ret = run_install(all_targets=True, vault_path=vault, is_global=False, uninstall=True)
        self.assertEqual(ret, 0)
        self.assertFalse(ag_plugin.exists())
        claude_after = json.loads(claude_mcp.read_text("utf-8"))
        self.assertNotIn("cadabby", claude_after.get("mcpServers", {}))

        # Refuses installing Antigravity plugin into a non-dot folder inside a vault
        (vault / ".cadabby.json").write_text("{}", "utf-8")
        bad_dest = vault / "antigravity_mcp_config.json"
        ok_bad, msg_bad = install_antigravity(dest_path=bad_dest, vault_path=vault)
        self.assertFalse(ok_bad)
        self.assertIn("cognitive domain", msg_bad)
        self.assertFalse(bad_dest.exists())

    def test_install_and_uninstall_claude_reject_non_dict_or_binary_configs(self):
        cfg = self.root / "bad-claude.json"
        for payload in (b"[1, 2, 3]", b'{"mcpServers": []}', b"\xff\xfe\x00\x00"):
            cfg.write_bytes(payload)
            ok_in, _ = install_claude(dest_path=cfg)
            ok_un, _ = uninstall_claude(dest_path=cfg)
            self.assertFalse(ok_in)
            self.assertFalse(ok_un)
            self.assertEqual(cfg.read_bytes(), payload)

    def test_is_cadabby_entry_and_entry_vault_resilience(self):
        # Must not raise on non-dict or non-list args
        self.assertFalse(_is_cadabby_entry(None))
        self.assertFalse(_is_cadabby_entry("string"))
        self.assertFalse(_is_cadabby_entry({"args": None}))
        self.assertFalse(_is_cadabby_entry({"args": 42}))
        self.assertIsNone(_entry_vault(None))
        self.assertIsNone(_entry_vault({"args": 123}))
        self.assertIsNone(_entry_vault({"args": None}))
        self.assertEqual(_entry_vault({"args": ["--vault", "/tmp/v"]}), "/tmp/v")

    def test_skill_install_idempotency_and_uninstall(self):
        """§7.6, §10 C22: --skill assembles cadabby-wiki from canonical assets cleanly and safely."""
        vault = self.root / "skill-vault"
        vault.mkdir(parents=True, exist_ok=True)
        (vault / ".cadabby.json").write_text('{"vault_name": "skill-vault"}\n', "utf-8")

        # Default paths
        self.assertEqual(default_skill_path(None), Path.home() / ".agents" / "skills" / "cadabby-wiki")
        self.assertEqual(default_skill_path(vault, is_global=True), Path.home() / ".agents" / "skills" / "cadabby-wiki")
        self.assertEqual(default_skill_path(vault, is_global=False), vault.resolve() / ".agents" / "skills" / "cadabby-wiki")

        skill_dest = self.root / "standalone" / "cadabby-wiki"

        # 1. Dry-run writes nothing
        ok, msg = install_skill(dest_path=skill_dest, dry_run=True)
        self.assertTrue(ok, msg)
        self.assertIn("[dry-run]", msg)
        self.assertFalse(skill_dest.exists())

        # 2. Install assembles SKILL.md and references/ byte-for-byte from assets/
        ok, msg = install_skill(dest_path=skill_dest)
        self.assertTrue(ok, msg)
        assets = get_assets_dir()
        expected = {
            "SKILL.md": assets / "plugins" / "cadabby" / "skills" / "cadabby-wiki" / "SKILL.md",
            "references/AGENTS.md": assets / "vault" / "AGENTS.md",
            "references/STYLE.md": assets / "vault" / "STYLE.md",
            "references/librarian.md": assets / "skills" / "librarian" / "SKILL.md",
            "references/technician.md": assets / "skills" / "technician" / "SKILL.md",
        }
        for rel, src in expected.items():
            self.assertEqual((skill_dest / rel).read_bytes(), src.read_bytes(), f"{rel} drifted")

        # 3. Second install is an idempotent no-op
        ok, msg = install_skill(dest_path=skill_dest)
        self.assertTrue(ok, msg)
        self.assertIn("unchanged", msg)

        # 4. Uninstall removes the bundle cleanly
        ok, msg = uninstall_skill(dest_path=skill_dest)
        self.assertTrue(ok, msg)
        self.assertFalse(skill_dest.exists())

        # 5. Never replaces or deletes a foreign directory or other skill, even with --force
        other_skill = self.root / "other-skill"
        other_skill.mkdir()
        (other_skill / "SKILL.md").write_text("---\nname: other-skill\n---\nKeep me.\n", "utf-8")
        for attempt in (
            lambda: install_skill(dest_path=other_skill, force=True),
            lambda: uninstall_skill(dest_path=other_skill),
        ):
            ok, msg = attempt()
            self.assertFalse(ok, msg)
            self.assertIn("not a Cadabby skill directory", msg)
            self.assertTrue((other_skill / "SKILL.md").exists())

        # 6. Refuses a target inside a vault's cognitive domain folder
        domain_target = vault / "wiki" / "cadabby-wiki"
        ok_dom, msg_dom = install_skill(dest_path=domain_target, vault_path=vault)
        self.assertFalse(ok_dom)
        self.assertIn("cognitive domain", msg_dom)
        self.assertFalse(domain_target.exists())

        # 7. Workspace install co-exists inside <vault>/.agents/skills/cadabby-wiki
        ret = run_install(skill=True, vault_path=vault, is_global=False)
        self.assertEqual(ret, 0)
        self.assertTrue((vault / ".agents" / "skills" / "cadabby-wiki" / "SKILL.md").exists())
        ret_un = run_install(skill=True, vault_path=vault, is_global=False, uninstall=True)
        self.assertEqual(ret_un, 0)
        self.assertFalse((vault / ".agents" / "skills" / "cadabby-wiki").exists())

    def test_workspace_cross_machine_mcp_auto_repair(self):
        """§7.6, §10 C85: cloned/moved workspace MCP configs re-bind without --force across POSIX & Windows paths."""
        from cadabby.installer import init_vault

        vault = self.root / "synced-vault"
        init_vault(vault, obsidian=False)

        claude_mcp = vault / ".mcp.json"
        ag_mcp = vault / ".agents" / "plugins" / "cadabby" / "mcp_config.json"

        cross_machine_cases = (
            {"command": "/Users/teammate/.local/bin/cadabby", "args": ["mcp", "--vault", "/Users/teammate/vaults/synced-vault"]},
            {"command": r"C:\Users\teammate\AppData\Local\Programs\cadabby\cadabby.exe", "args": ["mcp", "--vault", r"C:\Users\teammate\vaults\synced-vault"]},
        )
        for stale_entry in cross_machine_cases:
            with self.subTest(entry=stale_entry):
                payload = json.dumps({"mcpServers": {"cadabby": stale_entry}}, indent=2) + "\n"
                claude_mcp.write_text(payload, "utf-8")
                ag_mcp.write_text(payload, "utf-8")

                ok_c, msg_c = install_claude(vault_path=vault, force=False)
                self.assertTrue(ok_c, msg_c)
                self.assertIn("Re-bound stale Cadabby MCP entry", msg_c)

                ok_a, msg_a = install_antigravity(vault_path=vault, force=False)
                self.assertTrue(ok_a, msg_a)

                expected = make_mcp_server_entry(vault)
                self.assertEqual(json.loads(claude_mcp.read_text("utf-8"))["mcpServers"]["cadabby"], expected)
                self.assertEqual(json.loads(ag_mcp.read_text("utf-8"))["mcpServers"]["cadabby"], expected)

        # Foreign non-Cadabby entry inside workspace still refuses without --force
        claude_mcp.write_text(json.dumps({"mcpServers": {"cadabby": {"command": "/usr/local/bin/custom-tool", "args": ["serve"]}}}), "utf-8")
        ok_foreign, msg_foreign = install_claude(vault_path=vault, force=False)
        self.assertFalse(ok_foreign)
        self.assertIn("Conflict", msg_foreign)

    def test_doctor_reports_healthy_stale_and_legacy_environments(self):
        """§5.3, §7.6, §10 C85: read-only doctor reports errors (exit 3), warnings (exit 0), and leaves bytes untouched."""
        from cadabby.doctor import diagnose_environment, run_doctor
        from cadabby.errors import EXIT_ENVIRONMENT, EXIT_OK
        from cadabby.installer import init_vault, legacy_antigravity_path

        fake_home = self.root / "home"
        fake_home.mkdir()
        vault = self.root / "doc-vault"
        init_vault(vault, obsidian=False)

        # 1. Fresh vault is healthy (exit 0)
        report = diagnose_environment(vault, home=fake_home)
        self.assertTrue(report.ok)
        self.assertEqual(run_doctor(vault, home=fake_home), EXIT_OK)

        # 2. Stale cross-machine .mcp.json causes error (exit 3) without mutating file
        mcp_file = vault / ".mcp.json"
        stale_bytes = (
            json.dumps({"mcpServers": {"cadabby": {"command": "/nonexistent/bin/cadabby", "args": ["mcp", "--vault", "/other/v"]}}})
            + "\n"
        ).encode("utf-8")
        mcp_file.write_bytes(stale_bytes)
        bad_report = diagnose_environment(vault, home=fake_home)
        self.assertFalse(bad_report.ok)
        ws_claude = next(c for c in bad_report.checks if c.id == "workspace_claude_mcp")
        self.assertEqual(ws_claude.status, "error")
        self.assertEqual(run_doctor(vault, home=fake_home), EXIT_ENVIRONMENT)
        self.assertEqual(mcp_file.read_bytes(), stale_bytes)

        # 3. Auto-repair via run_install returns exit 0
        self.assertEqual(run_install(all_targets=True, vault_path=vault), 0)
        self.assertEqual(run_doctor(vault, home=fake_home), EXIT_OK)

        # 4. Legacy global Antigravity path and drifted shim emit warnings while staying exit 0
        legacy_dir = legacy_antigravity_path(fake_home)
        legacy_dir.mkdir(parents=True)
        cmd_file = vault / ".claude" / "commands" / "ingest.md"
        cmd_file.write_text("# drifted\n", "utf-8")

        warn_report = diagnose_environment(vault, home=fake_home)
        self.assertTrue(warn_report.ok)
        by_id = {c.id: c for c in warn_report.checks}
        self.assertEqual(by_id["global_antigravity_legacy"].status, "warning")
        self.assertEqual(by_id["workspace_shims"].status, "warning")
        self.assertEqual(run_doctor(vault, home=fake_home), EXIT_OK)

        # 5. Global-only mode outside any vault succeeds cleanly
        self.assertEqual(run_doctor(None, is_global=True, home=fake_home), EXIT_OK)


if __name__ == "__main__":
    unittest.main()

