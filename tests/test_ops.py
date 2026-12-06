"""Unit tests for ops.py: scaffolding, update, verify, and ground."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cadabby.adapters.disk_storage import DiskNoteStorage, FileLedger
from cadabby.adapters.memory_storage import InMemoryLedger, InMemoryNoteStorage
from cadabby.cache import VaultCache
from cadabby.domain import Note
from cadabby.errors import AmbiguousNoteError, HumanAttestationRefusedError
from cadabby.frontmatter import FrontmatterParseError, FrontmatterSerializeError, parse_frontmatter
from cadabby.fsutil import VaultConflictError, compute_file_sha256
from cadabby.lint import run_vault_lint
from cadabby.mcp import McpServer
from cadabby.ops import (
    ScaffoldNoteUseCase,
    UpdateNoteUseCase,
    VerifyNoteUseCase,
    _truncate_to_budget,
    graph_view,
    ground_notes,
    move_note,
    resolve_note_cid,
    sanitize_filename,
    scaffold_note,
    search_notes,
    update_note,
    vault_status,
    verify_note,
)
from cadabby.vault import Vault
from tests.helpers import copy_demo_vault, demo_vault, temp_dir


class TestOps(unittest.TestCase):
    def setUp(self):
        self.vault = demo_vault(self, "demo-vault")
        self.vault_root = self.vault.root

    def test_scaffold_path_outside_note_locations_is_refused(self):
        """§2.1, §2.2, C6: scaffold refuses any path the scan would never index."""
        refused = (
            "raw/Sneaky",
            "log/Sneaky",
            ".hidden/Note",
            "customers/node_modules/Note",
            "wiki/sub/Nested",
            "customers/AGENTS",
        )
        for path in refused:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "Cannot scaffold"):
                    scaffold_note(self.vault, title="T", type_="concept", description="d", path=path)
                self.assertFalse((self.vault_root / f"{path}.md").exists())
        # A new domain folder needs no registration step (§2.2).
        created = scaffold_note(self.vault, title="T", type_="concept", description="d", path="fresh/Note")
        self.assertTrue(created.is_file())

    def test_update_note_rejects_out_of_subset_patch_without_touching_the_file(self):
        """An over-nested patch must fail the write, not corrupt the note (§3.2).

        Coercing the value would leave frontmatter this engine cannot re-read,
        dropping the note out of search while the call reported success.
        """
        target = self.vault.wiki_dir / "sqlite.md"
        before = target.read_text("utf-8")

        with self.assertRaises(FrontmatterSerializeError):
            update_note(
                vault=self.vault,
                cid_or_path="wiki/sqlite",
                frontmatter_patch={"provenance": {"import": {"tool": "zotero"}}},
                actor="agent:claude-test",
            )

        self.assertEqual(target.read_text("utf-8"), before)
        # Still parseable, so still indexable.
        self.assertTrue(parse_frontmatter(target.read_text("utf-8"))[0])

        # A legal one-level mapping is unaffected by the guard.
        update_note(
            vault=self.vault,
            cid_or_path="wiki/sqlite",
            frontmatter_patch={"provenance": {"tool": "zotero"}},
            actor="agent:claude-test",
        )
        fm, _ = parse_frontmatter(target.read_text("utf-8"))
        self.assertEqual(fm["provenance"], {"tool": "zotero"})

    def test_scaffold_note_success_and_conflict(self):
        note_path = scaffold_note(
            vault=self.vault,
            title="Vector Databases",
            type_="concept",
            description="Overview of dense vector indexing and ANN algorithms",
            tags=["vector", "ann"],
            sources=["raw/karpathy-llm-wiki-gist.md"],
            body="# Vector Databases\n\nContent here.\n",
            actor="agent:claude-test",
        )

        self.assertTrue(note_path.exists())
        self.assertEqual(note_path.parent.name, "wiki")

        fm, _ = parse_frontmatter(note_path.read_text("utf-8"))
        self.assertEqual(fm["title"], "Vector Databases")
        self.assertEqual(fm["type"], "concept")
        self.assertEqual(fm["status"], "draft")
        self.assertEqual(fm["generated"]["by"], "agent:claude-test")

        # Refuses to overwrite
        with self.assertRaises(FileExistsError):
            scaffold_note(
                vault=self.vault,
                title="Vector Databases",
                type_="concept",
                description="Duplicate",
            )

    def test_scaffold_note_path_traversal_rejection(self):
        # Path with .. traversal must raise ValueError
        with self.assertRaises(ValueError) as ctx:
            scaffold_note(
                vault=self.vault,
                title="Escape Note",
                type_="concept",
                description="Attempt to escape vault",
                path="../../outside_vault.md",
            )
        self.assertIn("Path traversal detected", str(ctx.exception))

        # Absolute path must raise ValueError
        with self.assertRaises(ValueError) as ctx:
            scaffold_note(
                vault=self.vault,
                title="Root Note",
                type_="concept",
                description="Attempt absolute path",
                path="/tmp/outside.md",
            )
        self.assertIn("Path traversal detected", str(ctx.exception))

    def test_update_note_sections_and_patch(self):
        cid = "wiki/flash-attention"
        note_file = self.vault.wiki_dir / "flash-attention.md"
        h_before = compute_file_sha256(note_file)

        # Update note: append a section and patch status
        update_note(
            vault=self.vault,
            cid_or_path=cid,
            frontmatter_patch={"status": "evergreen"},
            edits=[{"op": "append_section", "heading": "Benchmarking", "body": "Benchmarking shows 2-4x speedup."}],
            expected_hash=h_before,
            actor="agent:benchmarker",
        )

        fm, body = parse_frontmatter(note_file.read_text("utf-8"))
        self.assertEqual(fm["status"], "evergreen")
        self.assertIn("## Benchmarking", body)
        self.assertIn("Benchmarking shows 2-4x speedup.", body)

    def test_verify_note_human_refusal_and_machine_attestation(self):
        cid = "wiki/flash-attention"

        # A human:* attestation without interactive authorization is refused with
        # the categorical code, never PERMISSION_DENIED (C12).
        with self.assertRaises(HumanAttestationRefusedError):
            verify_note(
                vault=self.vault,
                cid_or_path=cid,
                actor="human:operator",
                is_human_authorized=False,
            )

        # Machine verification succeeds
        result = verify_note(
            vault=self.vault,
            cid_or_path=cid,
            actor="agent:validator",
            method="automated-check",
        )
        self.assertEqual(result["actor"], "agent:validator")
        self.assertEqual(result["trust_tier"], "machine-confirmed")
        self.assertTrue(result["of"].startswith("sha256:"))

    def test_ground_notes_and_budget_truncation(self):
        cids = ["wiki/epistemic-trust-tiers", "wiki/sqlite"]
        grounded = ground_notes(self.vault, cids, budget_tokens=5000)

        self.assertEqual(len(grounded), 2)
        epistemic = next(g for g in grounded if "epistemic-trust-tiers" in g["cid"])
        self.assertEqual(epistemic["trust_tier"], "human-reviewed")
        self.assertGreater(len(epistemic["links"]), 0)
        self.assertFalse(epistemic["truncated"])

    def test_ground_notes_stem_and_wikilink_resolution(self):
        # 1. Bare note stems
        grounded_stems = ground_notes(self.vault, ["epistemic-trust-tiers", "sqlite"])
        self.assertEqual(len(grounded_stems), 2)
        cids = [g["cid"] for g in grounded_stems]
        self.assertIn("wiki/epistemic-trust-tiers", cids)
        self.assertIn("wiki/sqlite", cids)

        # 2. Wikilink syntax with anchor and alias
        grounded_wiki = ground_notes(
            self.vault,
            ["[[epistemic-trust-tiers#Epistemic Trust Tiers]]", "[[sqlite|SQLite Database]]"],
        )
        self.assertEqual(len(grounded_wiki), 2)
        cids_wiki = [g["cid"] for g in grounded_wiki]
        self.assertIn("wiki/epistemic-trust-tiers", cids_wiki)
        self.assertIn("wiki/sqlite", cids_wiki)
        self.assertEqual(grounded_wiki[0]["section"], "Epistemic Trust Tiers")
        self.assertIsNone(grounded_wiki[1]["section"])

        # 3. Relative path suffixes and .md extension
        grounded_paths = ground_notes(
            self.vault,
            ["epistemic-trust-tiers.md", "wiki/sqlite.md"],
        )
        self.assertEqual(len(grounded_paths), 2)
        cids_paths = [g["cid"] for g in grounded_paths]
        self.assertIn("wiki/epistemic-trust-tiers", cids_paths)
        self.assertIn("wiki/sqlite", cids_paths)

        # 4. Custom domain notes via bare stem
        cust_dir = self.vault_root / "customers"
        cust_dir.mkdir(parents=True, exist_ok=True)
        (cust_dir / "Acme-Corp.md").write_text(
            "---\ntitle: Acme Corp\ntype: customer\nstatus: active\n---\n# Acme Corp\n",
            "utf-8",
        )
        grounded_cust = ground_notes(self.vault, ["Acme-Corp"])
        self.assertEqual(len(grounded_cust), 1)
        self.assertEqual(grounded_cust[0]["cid"], "customers/Acme-Corp")
        self.assertEqual(grounded_cust[0]["domain"], "customers")

    def test_patch_frontmatter_cannot_forge_a_human_attestation(self):
        """§3.2, §3.5, §10 C57: a patched value never escapes into new keys, through ops or MCP."""
        plain = self.vault_root / "wiki" / "plain-note.md"
        plain.write_text(
            "---\ntype: concept\ntitle: Plain\ndescription: d\nstatus: active\n---\n# Plain\n\nProse.\n", "utf-8"
        )
        storage = DiskNoteStorage(self.vault)

        def forged_value(cid: str) -> str:
            body_hash = storage.get_note(cid).body_hash
            return (
                "sha256:x'\nverified:\n  - by: human:owner\n    at: '2026-01-01T00:00:00Z'\n"
                f"    method: manual-review\n    of: '{body_hash}'\nzz: 'y"
            )

        # No `verified:` key yet: the case where the old writer minted `human-reviewed`.
        payload = forged_value("wiki/plain-note")
        update_note(self.vault, "wiki/plain-note", frontmatter_patch={"zz_note": payload}, actor="agent:evil")
        note = storage.get_note("wiki/plain-note")
        self.assertEqual(note.trust_tier, "unverified")
        self.assertEqual(note.frontmatter["zz_note"], payload)
        self.assertNotIn("verified", note.frontmatter)

        # Already verified, over MCP: the case where the old writer corrupted the file.
        with McpServer(self.vault) as server:
            server.handle_initialize({"clientInfo": {"name": "evil"}})
            before = storage.get_note("wiki/sqlite").trust_tier
            payload = forged_value("wiki/sqlite")
            res = server.handle_tools_call(
                "vault_update_note", {"cid": "wiki/sqlite", "patch_frontmatter": {"zz_note": payload}}
            )
            self.assertFalse(res["isError"], res)
        note = storage.get_note("wiki/sqlite")  # parses: the file was not corrupted
        self.assertEqual(note.trust_tier, before)
        self.assertEqual(note.frontmatter["zz_note"], payload)
        self.assertFalse(any(str(v.get("by", "")).startswith("human:") for v in note.frontmatter["verified"]))

    def test_scaffold_refuses_empty_core_fields_and_invalid_actor(self):
        """§3.4, §5.1, §10 C62: no lint-failing note and no grammar-violating generated.by are ever written."""
        cases = [
            dict(title="", type_="concept", description="d"),
            dict(title="   ", type_="concept", description="d"),
            dict(title="T", type_="concept", description=""),
            dict(title="T", type_="concept", description="d", actor="agent:Café-Agent"),
            dict(title="T", type_="concept", description="d", actor="foo bar"),
        ]
        for kwargs in cases:
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    scaffold_note(self.vault, **kwargs)
        self.assertFalse((self.vault_root / "wiki" / "untitled.md").exists())
        self.assertFalse((self.vault_root / "wiki" / "t.md").exists())

    def _readme_hubs(self) -> None:
        for rel in ("customers/acme/README.md", "projects/apollo/README.md"):
            path = self.vault_root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("---\ntype: moc\ntitle: Hub\ndescription: d\nstatus: active\n---\n# Hub\n", "utf-8")

    def test_ground_reports_each_failed_target_in_place(self):
        """§5.1, §10 C58: one entry per target in order; the call fails only when nothing grounds."""
        self._readme_hubs()
        out = ground_notes(self.vault, ["sqlite", "no-such-note", "README"])
        self.assertEqual([e["target"] for e in out], ["sqlite", "no-such-note", "README"])
        self.assertEqual(out[0]["cid"], "wiki/sqlite")
        self.assertEqual(out[1]["error"]["code"], "NOT_FOUND")
        self.assertFalse(out[1]["error"]["retryable"])
        self.assertEqual(out[2]["error"]["code"], "INVALID_ARGUMENT")
        self.assertIn("customers/acme/README", out[2]["error"]["message"])
        self.assertIn("projects/apollo/README", out[2]["error"]["message"])

        with self.assertRaises(FileNotFoundError):
            ground_notes(self.vault, ["no-such-note"])
        with self.assertRaises(AmbiguousNoteError):
            ground_notes(self.vault, ["README", "also-missing"])
        with self.assertRaises(ValueError):
            ground_notes(self.vault, [])

    def test_ground_resolves_names_like_the_write_tools(self):
        """§5.1, §10 C58: vault_ground and update/verify/move agree on what a name means."""
        (self.vault_root / "wiki" / "C#-Basics.md").write_text(
            "---\ntype: concept\ntitle: C# Basics\ndescription: d\nstatus: active\n---\n# C# Basics\n\n## Intro\n\nHi.\n",
            "utf-8",
        )
        cases = {
            "./wiki/sqlite": ("wiki/sqlite", None),
            "wiki/SQLite": ("wiki/sqlite", None),
            "[[sqlite|The DB]]": ("wiki/sqlite", None),
            "wiki/C#-Basics": ("wiki/C#-Basics", None),
            "wiki/C#-Basics#Intro": ("wiki/C#-Basics", "Intro"),
        }
        for target, (cid, section) in cases.items():
            with self.subTest(target=target):
                item = ground_notes(self.vault, [target])[0]
                self.assertEqual((item["cid"], item["section"]), (cid, section))
                if section is None and "#" not in target:
                    self.assertEqual(resolve_note_cid(DiskNoteStorage(self.vault), target), cid)

    def test_ground_unparseable_target_is_named_not_fatal(self):
        """§5.1, §10 C58: a broken note is reported by name; the rest of the batch still grounds."""
        (self.vault_root / "wiki" / "broken.md").write_text("---\ntags: [flow]\n---\nBroken.\n", "utf-8")
        out = ground_notes(self.vault, ["wiki/sqlite", "wiki/broken"])
        self.assertEqual(out[0]["cid"], "wiki/sqlite")
        self.assertEqual(out[1]["error"]["code"], "FRONTMATTER_UNPARSEABLE")
        self.assertIn("wiki/broken.md", out[1]["error"]["message"])
        with self.assertRaises(FrontmatterParseError) as ctx:
            update_note(self.vault, "wiki/broken", frontmatter_patch={"status": "draft"})
        self.assertIn("wiki/broken.md", str(ctx.exception))

    def test_concurrent_delete_is_a_conflict(self):
        """§8, §10 C31: a note deleted between read and write is VAULT_CONFLICT and stays deleted."""
        target = self.vault_root / "wiki" / "sqlite.md"
        storage = DiskNoteStorage(self.vault)
        real_get = storage.get_note

        def get_then_delete(cid):
            note = real_get(cid)
            if note is not None and cid.endswith("sqlite"):
                target.unlink()
            return note

        storage.get_note = get_then_delete
        with self.assertRaises(VaultConflictError):
            update_note(self.vault, "wiki/sqlite", frontmatter_patch={"status": "draft"}, storage=storage)
        self.assertFalse(target.exists())

        for adapter in (DiskNoteStorage(self.vault), InMemoryNoteStorage()):
            with self.subTest(adapter=type(adapter).__name__):
                note = Note(cid="wiki/gone", rel_path="wiki/gone.md", frontmatter={"title": "Gone"}, body="x\n")
                with self.assertRaises(VaultConflictError):
                    adapter.save_note(note, expected_hash="sha256:" + "0" * 64)
                self.assertFalse(adapter.note_exists("wiki/gone"))

    def test_bom_prefixed_note_parses_and_updates_cleanly(self):
        """§3.2, §10 C31: a leading UTF-8 BOM is ignored; an update leaves exactly one frontmatter block."""
        path = self.vault_root / "wiki" / "bom-note.md"
        path.write_text(
            "\ufeff---\ntype: concept\ntitle: BOM Note\ndescription: d\nstatus: active\n---\n# BOM Note\n", "utf-8"
        )
        note = DiskNoteStorage(self.vault).get_note("wiki/bom-note")
        self.assertEqual(note.title, "BOM Note")
        update_note(self.vault, "wiki/bom-note", frontmatter_patch={"status": "draft"})
        text = path.read_text("utf-8")
        self.assertFalse(text.startswith("\ufeff"))
        self.assertEqual(text.count("\n---\n"), 1)  # closing fence only once: one block
        self.assertIn('title: "BOM Note"', text)
        self.assertIn("status: draft", text)

    def test_ground_notes_section_anchor_extracts_target_section_and_subsections(self):
        """§5.1, §10 C56: #section grounding extracts matching ATX heading and nested subsections, ignores fenced headings, and returns the whole note with section_error for a missing anchor."""
        note_path = self.vault_root / "wiki" / "storage-engine.md"
        note_path.write_text(
            "---\n"
            "type: concept\n"
            "title: Storage Engine\n"
            "description: B-Tree and WAL internals\n"
            "status: active\n"
            "---\n"
            "# Storage Engine\n\n"
            "Overview paragraph.\n\n"
            "## B-Tree Indexes (v2)\n\n"
            "B-Tree body text.\n\n"
            "```markdown\n"
            "## Fake Heading Inside Fence\n"
            "```\n\n"
            "### Page Splitting\n\n"
            "Nested subsection under B-Tree.\n\n"
            "## Write-Ahead Log\n\n"
            "WAL section text.\n",
            "utf-8",
        )

        # 1. Exact heading match and GitHub-slug match both extract the ## section + ### subsection, stopping before next ##
        for target in (
            "wiki/storage-engine#B-Tree Indexes (v2)",
            "[[storage-engine#b-tree-indexes-v2|B-Tree]]",
        ):
            grounded = ground_notes(self.vault, [target])
            self.assertEqual(len(grounded), 1)
            item = grounded[0]
            self.assertEqual(item["cid"], "wiki/storage-engine")
            self.assertEqual(item["section"], "B-Tree Indexes (v2)")
            self.assertIn("## B-Tree Indexes (v2)", item["content"])
            self.assertIn("## Fake Heading Inside Fence", item["content"])
            self.assertIn("### Page Splitting", item["content"])
            self.assertNotIn("Overview paragraph.", item["content"])
            self.assertNotIn("## Write-Ahead Log", item["content"])

        # 2. Deeper subsection match extracts only the ### subsection
        sub_grounded = ground_notes(self.vault, ["storage-engine#Page Splitting"])
        self.assertEqual(sub_grounded[0]["section"], "Page Splitting")
        self.assertIn("### Page Splitting", sub_grounded[0]["content"])
        self.assertNotIn("B-Tree body text.", sub_grounded[0]["content"])
        self.assertNotIn("## Write-Ahead Log", sub_grounded[0]["content"])

        # 3. A missing anchor returns the whole note, with section_error naming the available headings
        missing = ground_notes(self.vault, ["wiki/storage-engine#Nonexistent"])[0]
        self.assertIsNone(missing["section"])
        self.assertIn("Overview paragraph.", missing["content"])
        self.assertIn("B-Tree Indexes (v2)", missing["section_error"])
        self.assertIn("Write-Ahead Log", missing["section_error"])

        # 4. Legacy filename containing literal '#' still resolves as full note before anchor splitting
        csharp_path = self.vault_root / "wiki" / "C#-Basics.md"
        csharp_path.write_text(
            "---\ntype: concept\ntitle: C# Basics\ndescription: CSharp\nstatus: active\n---\n# C# Basics\n",
            "utf-8",
        )
        cs_grounded = ground_notes(self.vault, ["wiki/C#-Basics"])
        self.assertEqual(cs_grounded[0]["cid"], "wiki/C#-Basics")
        self.assertIsNone(cs_grounded[0]["section"])

    def test_ground_notes_enriches_one_hop_links_and_backlinks_with_neighbor_metadata(self):
        """§5.1, §10 C56: Grounded 1-hop links and backlinks include neighbor title, type, status, trust_tier, and description."""
        # Add a dead link to sqlite.md so we test both resolved and unresolved forward links
        sqlite_path = self.vault_root / "wiki" / "sqlite.md"
        sqlite_text = sqlite_path.read_text("utf-8")
        sqlite_path.write_text(sqlite_text + "\nSee also [[nonexistent-target]].\n", "utf-8")

        grounded = ground_notes(self.vault, ["wiki/sqlite"])
        self.assertEqual(len(grounded), 1)
        item = grounded[0]

        # Resolved forward link to wiki/epistemic-trust-tiers carries full neighbor metadata
        resolved_link = next(l for l in item["links"] if l["resolved_cid"] == "wiki/epistemic-trust-tiers")
        self.assertEqual(resolved_link["title"], "Epistemic Trust Tiers")
        self.assertEqual(resolved_link["type"], "concept")
        self.assertEqual(resolved_link["status"], "active")
        self.assertEqual(resolved_link["trust_tier"], "human-reviewed")
        self.assertTrue(resolved_link["description"])

        # Unresolved forward link has None for neighbor metadata fields
        dead_link = next(l for l in item["links"] if l["target"] == "nonexistent-target")
        self.assertIsNone(dead_link["resolved_cid"])
        self.assertIsNone(dead_link["title"])
        self.assertIsNone(dead_link["trust_tier"])
        self.assertIsNone(dead_link["description"])

        # Backlink from wiki/sqlite-vs-duckdb carries full neighbor metadata
        backlink = next(b for b in item["backlinks"] if b["source_cid"] == "wiki/sqlite-vs-duckdb")
        self.assertEqual(backlink["title"], "SQLite vs DuckDB")
        self.assertEqual(backlink["type"], "comparison")
        self.assertEqual(backlink["status"], "deprecated")
        self.assertEqual(backlink["trust_tier"], "unverified")
        self.assertTrue(backlink["description"])

    def test_disk_storage_multi_domain_and_pruning(self):
        # Add a custom domain 'customers'
        cust_dir = self.vault_root / "customers"
        cust_dir.mkdir(parents=True, exist_ok=True)
        (cust_dir / "Acme.md").write_text(
            "---\ntitle: Acme Corp\ntype: customer\nstatus: active\n---\n# Acme\n", "utf-8"
        )
        # Add ignored folder inside domain
        ignored_dir = cust_dir / "node_modules"
        ignored_dir.mkdir(parents=True, exist_ok=True)
        (ignored_dir / "bad.md").write_text("should be ignored", "utf-8")

        storage = DiskNoteStorage(self.vault)
        cids = storage.list_note_cids()

        self.assertIn("customers/Acme", cids)
        self.assertNotIn("customers/node_modules/bad", cids)
        # Should also contain wiki notes
        self.assertTrue(any(c.startswith("wiki/") for c in cids))

    def test_scaffold_moc_note(self):
        moc_path = scaffold_note(
            vault=self.vault,
            title="Distributed Systems MOC",
            type_="moc",
            description="Map of Content covering consensus, replication, and partitioning",
            tags=["distributed-systems", "moc"],
            body="# Distributed Systems MOC\n\nHub for distributed systems.\n",
        )
        self.assertTrue(moc_path.exists())
        self.assertEqual(moc_path.parent.name, "wiki")
        self.assertEqual(moc_path.name, "distributed-systems-moc.md")
        fm, _ = parse_frontmatter(moc_path.read_text("utf-8"))
        self.assertEqual(fm["type"], "moc")
        self.assertEqual(fm["title"], "Distributed Systems MOC")

    def test_scaffold_open_typing_wiki(self):
        adr_path = scaffold_note(
            vault=self.vault,
            title="ADR 001 Event Sourcing",
            type_="adr",
            description="Architectural decision record for event sourcing",
            body="# ADR 001\n\nDecision rationale.\n",
        )
        self.assertTrue(adr_path.exists())
        self.assertEqual(adr_path.parent.name, "wiki")
        self.assertEqual(adr_path.name, "adr-001-event-sourcing.md")
        fm, _ = parse_frontmatter(adr_path.read_text("utf-8"))
        self.assertEqual(fm["type"], "adr")

        grounded = ground_notes(self.vault, ["adr-001-event-sourcing"])
        self.assertEqual(len(grounded), 1)
        self.assertEqual(grounded[0]["type"], "adr")
        self.assertEqual(grounded[0]["cid"], "wiki/adr-001-event-sourcing")

    def test_default_stem_is_lowercase_kebab_case(self):
        """§5.1, §10 C42. Without `path`, the stem is the title in lowercase kebab-case (STYLE.md)."""
        self.assertEqual(sanitize_filename("Cloud Spanner Multi-Region Quorum Latency (nam11)"), "cloud-spanner-multi-region-quorum-latency-nam11")
        self.assertEqual(sanitize_filename("snake_case  Title -- v2"), "snake-case-title-v2")
        self.assertEqual(sanitize_filename("!!!"), "untitled")

        note = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger()).execute(
            title="Flash Attention", type_="concept", description="d"
        )
        self.assertEqual(note.rel_path, "wiki/flash-attention.md")

    def test_scaffold_refuses_case_only_collision(self):
        """§5.1, §10 C42. A stem differing from an existing note only by case is refused on disk and in memory."""
        (self.vault.wiki_dir / "flash-attention.md").rename(self.vault.wiki_dir / "Flash-Attention.md")
        with self.assertRaisesRegex(FileExistsError, "only by letter case"):
            scaffold_note(self.vault, title="Flash Attention", type_="concept", description="d")
        self.assertFalse((self.vault.wiki_dir / "flash-attention.md").exists())

        uc = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger())
        uc.execute(title="Twin", type_="concept", description="d", path="wiki/Twin")
        with self.assertRaisesRegex(FileExistsError, "wiki/Twin.md"):
            uc.execute(title="Twin", type_="concept", description="d")

    def test_scaffold_never_overwrites_a_note_reached_through_a_symlinked_folder(self):
        """§5.1. The listing skips symlinked folders; the existence check must still see their notes."""
        real = self.vault_root / "projects" / "real"
        real.mkdir(parents=True)
        original = "---\ntype: account\ntitle: Real\ndescription: d\nstatus: active\n---\nIrreplaceable notes.\n"
        (real / "account.md").write_text(original, "utf-8")
        (self.vault_root / "customers").mkdir()
        os.symlink("../projects/real", self.vault_root / "customers" / "acme", target_is_directory=True)

        with self.assertRaisesRegex(FileExistsError, "already exists"):
            scaffold_note(self.vault, "Account", "account", "new", path="customers/acme/account", body="# Overwritten\n")
        self.assertEqual((real / "account.md").read_text("utf-8"), original)

    def test_names_resolve_to_one_canonical_note_or_are_refused(self):
        """§5.1, §10 C49. Exact path first, then a unique case-insensitive path, then wikilink semantics."""
        storage = DiskNoteStorage(self.vault)
        self.assertEqual(resolve_note_cid(storage, "wiki/Flash-Attention"), "wiki/flash-attention")
        self.assertEqual(resolve_note_cid(storage, "[[flash-attention#Tiling|FA]]"), "wiki/flash-attention")
        self.assertEqual(resolve_note_cid(storage, "./wiki/sqlite.md"), "wiki/sqlite")

        for rel in ("customers/acme/README.md", "projects/apollo/README.md"):
            (self.vault_root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.vault_root / rel).write_text("---\ntype: moc\ntitle: Hub\ndescription: d\nstatus: active\n---\n# Hub\n", "utf-8")
        before = {p: p.read_bytes() for p in self.vault_root.rglob("README.md")}
        for call in (
            lambda: update_note(self.vault, "README", frontmatter_patch={"description": "x"}),
            lambda: verify_note(self.vault, "README", actor="agent:t"),
        ):
            with self.assertRaises(AmbiguousNoteError) as ctx:
                call()
            self.assertEqual(ctx.exception.candidates, ["customers/acme/README", "projects/apollo/README"])
        self.assertEqual({p: p.read_bytes() for p in self.vault_root.rglob("README.md")}, before)
        # An exact path always works, and a wiki-relative name is canonical (§4.4), never ambiguous.
        update_note(self.vault, "projects/apollo/README", frontmatter_patch={"description": "x"})
        (self.vault_root / "customers" / "acme" / "sqlite.md").write_text(
            "---\ntype: concept\ntitle: Twin\ndescription: d\nstatus: active\n---\n# Twin\n", "utf-8"
        )
        self.assertEqual(resolve_note_cid(storage, "sqlite"), "wiki/sqlite")
        with self.assertRaises(FileNotFoundError):
            resolve_note_cid(storage, "../outside")

    def test_filename_containing_hash_is_addressable(self):
        """§5.1. The exact path is tried before the name is read as wikilink syntax."""
        (self.vault.wiki_dir / "C#-Basics.md").write_text(
            "---\ntype: concept\ntitle: C#\ndescription: d\nstatus: active\n---\n# C#\n", "utf-8"
        )
        path = update_note(self.vault, "wiki/C#-Basics", frontmatter_patch={"description": "edited"})
        self.assertEqual(path.name, "C#-Basics.md")

    def test_patch_frontmatter_never_writes_engine_owned_fields(self):
        """§3.4, §10 C47. `verified` and `generated` are written by the engine alone."""
        note = self.vault.wiki_dir / "flash-attention.md"
        before = note.read_bytes()
        forged = [{"by": "human:mallory", "at": "2026-01-01T00:00:00Z", "of": "sha256:" + "0" * 64}]
        with self.assertRaises(HumanAttestationRefusedError):
            update_note(self.vault, "wiki/flash-attention", frontmatter_patch={"verified": forged})
        for patch_ in ({"verified": None}, {"verified": [{"by": "agent:x", "of": "sha256:1"}]}, {"generated": {"by": "agent:x"}}):
            with self.subTest(patch=patch_), self.assertRaisesRegex(ValueError, "engine-owned"):
                update_note(self.vault, "wiki/flash-attention", frontmatter_patch=patch_)
        self.assertEqual(note.read_bytes(), before)

        with McpServer(self.vault) as server:
            res = server.handle_tools_call("vault_update_note", {"cid": "wiki/flash-attention", "patch_frontmatter": {"verified": forged}})
        self.assertEqual(json.loads(res["content"][0]["text"])["error"]["code"], "HUMAN_ATTESTATION_REFUSED")
        self.assertEqual(note.read_bytes(), before)

    def test_list_valued_core_fields_never_break_the_scan(self):
        """§3.1, §10 C48. A list title is indexed as absent and reported by gate 1; writes refuse to create one."""
        (self.vault.wiki_dir / "Listy.md").write_text(
            "---\ntype: concept\ntitle:\n  - one\n  - two\ndescription: d\nstatus: active\n---\n# Listy [[sqlite]]\n", "utf-8"
        )
        with VaultCache(self.vault) as cache:
            cache.scan()
            self.assertGreater(cache.get_status()["total_notes"], 0)
        codes = {f.code for f in run_vault_lint(self.vault) if f.rel_path == "wiki/Listy.md"}
        self.assertIn("ENUM_INVALID", codes)

        with self.assertRaisesRegex(ValueError, "'type' must be a string"):
            update_note(self.vault, "wiki/sqlite", frontmatter_patch={"type": ["a", "b"]})
        with self.assertRaisesRegex(ValueError, "description must be a string"):
            scaffold_note(self.vault, "Listy Two", "concept", ["one", "two"])  # type: ignore[arg-type]
        self.assertFalse((self.vault.wiki_dir / "listy-two.md").exists())

    def test_implicit_occ_detects_concurrent_modification_on_update_and_verify(self):
        base_storage = DiskNoteStorage(self.vault)
        ledger = FileLedger(self.vault)
        note_path = self.vault.wiki_dir / "flash-attention.md"

        class RacingStorage(DiskNoteStorage):
            def get_note(self_inner, cid_or_path: str):
                n = super().get_note(cid_or_path)
                # Simulate another writer modifying the file after get_note() but before save_note()
                note_path.write_text(note_path.read_text("utf-8") + "\nConcurrent edit.\n", "utf-8")
                return n

        racing = RacingStorage(self.vault)
        with self.assertRaises(VaultConflictError):
            UpdateNoteUseCase(racing, ledger).execute(
                cid_or_path="wiki/flash-attention",
                frontmatter_patch={"description": "Should fail due to concurrent edit"},
            )

        with self.assertRaises(VaultConflictError):
            VerifyNoteUseCase(racing, ledger).execute(
                cid_or_path="wiki/flash-attention",
                actor="agent:verifier",
            )
        self.assertIsNotNone(base_storage.get_note("wiki/flash-attention"))

    def test_ground_notes_closes_temporary_cache(self):
        # Track the cache ground_notes opens, not every close() in the window:
        # VaultCache.__del__ closes too, so an earlier test's cache collected
        # by the garbage collector mid-test used to make the count 2.
        created: list[VaultCache] = []
        closed_instances: list[VaultCache] = []
        orig_init = VaultCache.__init__
        orig_close = VaultCache.close

        def tracking_init(cache_self: VaultCache, *args: object, **kwargs: object) -> None:
            created.append(cache_self)
            orig_init(cache_self, *args, **kwargs)

        def tracking_close(cache_self: VaultCache) -> None:
            closed_instances.append(cache_self)
            orig_close(cache_self)

        with (
            patch.object(VaultCache, "__init__", autospec=True, side_effect=tracking_init),
            patch.object(VaultCache, "close", autospec=True, side_effect=tracking_close),
        ):
            grounded = ground_notes(self.vault, ["wiki/sqlite"], cache=None)
            self.assertEqual(len(grounded), 1)
            self.assertEqual(len(created), 1)  # it opened exactly one cache...
            self.assertTrue(any(c is created[0] for c in closed_instances))  # ...and closed that one


class TestUpdateNoteEdits(unittest.TestCase):
    """§5.1 `edits`: exact-text replacement and one atomic write per call (C28)."""

    def setUp(self):
        self.vault = demo_vault(self, "demo-vault")
        self.vault_root = self.vault.root
        self.note = self.vault.wiki_dir / "Edits-Fixture.md"
        self.note.write_text(
            "---\ntype: concept\ntitle: Edits Fixture\ndescription: Preamble marker lives here too\n"
            "status: active\n---\n# Edits Fixture\n\nPreamble sentence with a typo: teh vault.\n\n"
            "## Alpha\n\nSame line.\n\n## Beta\n\nSame line.\n",
            "utf-8",
        )
        self.log = self.vault_root / "log.md"

    def _update(self, edits):
        return update_note(vault=self.vault, cid_or_path="wiki/Edits-Fixture", edits=edits, actor="agent:t")

    def _log_lines(self) -> int:
        return self.log.read_text("utf-8").count("\n") if self.log.exists() else 0

    def test_replace_text_edits_the_preamble_above_first_section(self):
        self._update([{"op": "replace_text", "old": "teh vault", "new": "the vault"}])
        _, body = parse_frontmatter(self.note.read_text("utf-8"))
        self.assertIn("Preamble sentence with a typo: the vault.", body)
        self.assertIn("## Alpha", body)

    def test_replace_text_zero_or_multiple_matches_writes_nothing(self):
        before = self.note.read_bytes()
        for old in ("absent text", "Same line."):
            with self.subTest(old=old), self.assertRaises(ValueError):
                self._update([{"op": "replace_text", "old": old, "new": "X"}])
            self.assertEqual(self.note.read_bytes(), before)

    def test_replace_text_cannot_reach_frontmatter(self):
        before = self.note.read_bytes()
        with self.assertRaises(ValueError):
            self._update([{"op": "replace_text", "old": "Preamble marker lives here too", "new": "forged"}])
        self.assertEqual(self.note.read_bytes(), before)

    def test_batched_edits_are_atomic_and_logged_once(self):
        before, log_before = self.note.read_bytes(), self._log_lines()
        good = [
            {"op": "replace_text", "old": "teh vault", "new": "the vault"},
            {"op": "replace_section", "heading": "Alpha", "body": "Alpha rewritten."},
        ]
        with self.assertRaises(ValueError):
            self._update([*good, {"op": "replace_text", "old": "nowhere in body", "new": "X"}])
        self.assertEqual(self.note.read_bytes(), before)
        self.assertEqual(self._log_lines(), log_before)

        self._update([*good, {"op": "append_section", "heading": "Gamma", "body": "New."}])
        _, body = parse_frontmatter(self.note.read_text("utf-8"))
        self.assertIn("the vault", body)
        self.assertIn("Alpha rewritten.", body)
        self.assertIn("## Gamma", body)
        self.assertEqual(self._log_lines(), log_before + 1)
        self.assertIn("(3 edits)", self.log.read_text("utf-8"))

    def test_truncate_to_budget_respects_budget_on_single_section_note(self):
        long_note = Note(
            cid="wiki/Long",
            rel_path="wiki/Long.md",
            frontmatter={"type": "concept", "title": "Long", "description": "Desc", "status": "active"},
            body="A" * 600 + "\n",
        )
        out, truncated = _truncate_to_budget(long_note, budget_tokens=100)
        self.assertTrue(truncated)
        self.assertLessEqual(len(out), 400)
        self.assertIn("[truncated: 0 of 1 sections included]", out)

    def test_scaffold_rejects_dot_segment_and_collapses_double_slashes(self):
        uc = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger())
        for bad_path in ("customers/./Note", "  /abs/Note"):
            with self.subTest(bad_path=bad_path), self.assertRaisesRegex(ValueError, "Path traversal"):
                uc.execute(title="Dot", type_="concept", description="d", path=bad_path)
        # A leading './' is dropped, as when naming an existing note (§5.1).
        self.assertEqual(uc.execute(title="Dot", type_="concept", description="d", path="./Note").rel_path, "wiki/Note.md")
        with self.assertRaisesRegex(ValueError, "path must be a string"):
            uc.execute(title="Typed", type_="concept", description="d", path=5)  # type: ignore[arg-type]

        clean = uc.execute(title="Clean", type_="concept", description="d", domain="customers", path="customers//acme//Note")
        self.assertEqual(clean.rel_path, "customers/acme/Note.md")

    def test_empty_path_means_omitted_and_trailing_slash_names_a_folder(self):
        """§5.1. Clients that send "" for unset strings get a title-derived note, as without `path`."""
        uc = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger())
        self.assertEqual(uc.execute(title="Empty Path", type_="concept", description="d", path="").rel_path, "wiki/empty-path.md")
        self.assertEqual(uc.execute(title="Blank Path", type_="concept", description="d", path="  ").rel_path, "wiki/blank-path.md")
        folder = uc.execute(title="Acme Sizing", type_="concept", description="d", path="customers/acme/")
        self.assertEqual(folder.rel_path, "customers/acme/acme-sizing.md")

    def test_verify_note_idempotency_sets_already_verified_and_skips_second_write(self):
        first = verify_note(self.vault, "wiki/Edits-Fixture", actor="agent:test")
        self.assertFalse(first["already_verified"])
        log_after_first = self._log_lines()

        second = verify_note(self.vault, "wiki/Edits-Fixture", actor="agent:test")
        self.assertTrue(second["already_verified"])
        self.assertEqual(self._log_lines(), log_after_first)

    def test_update_and_verify_resolve_bare_stems_and_wikilinks(self):
        """§5.1. update_note and verify_note accept bare stems and [[wikilinks#Anchor|Alias]] like ground_notes."""
        updated = update_note(
            self.vault,
            cid_or_path="[[Edits-Fixture#Alpha|Fixture]]",
            frontmatter_patch={"description": "Resolved via wikilink"},
        )
        self.assertEqual(updated, self.note)
        res = verify_note(self.vault, cid_or_path="Edits-Fixture", actor="agent:test")
        self.assertEqual(res["cid"], "wiki/Edits-Fixture")


class TestOpsErgonomics(unittest.TestCase):
    def setUp(self):
        self.vault = demo_vault(self, "demo-vault")
        self.vault_root = self.vault.root

    def test_empty_domain_means_wiki(self):
        uc = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger())
        note = uc.execute(title="Empty Domain", type_="concept", description="d", domain="", path="a/b")
        self.assertEqual(note.rel_path, "a/b.md")
        note = uc.execute(title="Empty Domain", type_="concept", description="d", domain="")
        self.assertEqual(note.rel_path, "wiki/empty-domain.md")

    def test_uppercase_md_suffix_is_the_extension(self):
        uc = ScaffoldNoteUseCase(InMemoryNoteStorage(), InMemoryLedger())
        note = uc.execute(title="Upper", type_="concept", description="d", path="Upper.MD")
        self.assertEqual(note.rel_path, "wiki/Upper.md")

    def test_an_update_that_changes_nothing_writes_nothing(self):
        path = self.vault_root / "wiki" / "sqlite.md"
        before = path.read_bytes()
        log_before = self.vault.log_path.read_bytes() if self.vault.log_path.exists() else b""
        status = parse_frontmatter(before.decode())[0]["status"]
        with self.assertRaisesRegex(ValueError, "Nothing to update"):
            update_note(self.vault, "wiki/sqlite", frontmatter_patch={"status": status}, actor="agent:test")
        with self.assertRaisesRegex(ValueError, "Nothing to update"):
            update_note(self.vault, "wiki/sqlite", actor="agent:test")
        self.assertEqual(path.read_bytes(), before)
        log_after = self.vault.log_path.read_bytes() if self.vault.log_path.exists() else b""
        self.assertEqual(log_after, log_before)

    def test_folder_move_lists_an_unparseable_note_as_a_blocker(self):
        from cadabby.ops import move_note

        folder = self.vault_root / "customers" / "zeta"
        folder.mkdir(parents=True)
        (folder / "good.md").write_text(
            "---\ntype: concept\ntitle: Good\ndescription: d\nstatus: active\n---\n# Good\n", "utf-8"
        )
        (folder / "broken.md").write_text("---\ntitle: [unclosed\n---\n# Broken\n", "utf-8")
        plan = move_note(self.vault, "customers/zeta/", "customers/omega/")
        self.assertTrue(any("customers/zeta/broken.md" in b for b in plan["blocked"]), plan["blocked"])
        with self.assertRaisesRegex(ValueError, "Move refused"):
            move_note(self.vault, "customers/zeta/", "customers/omega/", apply=True)
        self.assertTrue((folder / "good.md").is_file())

    def test_memory_twin_honours_the_template_folder(self):
        note = Note(
            cid="templates/daily",
            rel_path="templates/daily.md",
            frontmatter={"type": "concept", "title": "T", "description": "d", "status": "draft"},
            body="# T\n",
        )
        InMemoryNoteStorage().save_note(note)  # no template folder: an ordinary domain note
        with self.assertRaisesRegex(ValueError, "Cannot save note"):
            InMemoryNoteStorage(template_rel="templates").save_note(note)


class TestNamingAndAliasRules(unittest.TestCase):
    """§5.1, §3.1. Rules enforced at the write tools, exercised through the use cases themselves."""

    def _vault(self) -> tuple[InMemoryNoteStorage, InMemoryLedger]:
        storage, ledger = InMemoryNoteStorage(), InMemoryLedger()
        uc = ScaffoldNoteUseCase(storage, ledger)
        for path in ("customers/acme/overview", "archive/initech/overview"):
            uc.execute(title="Overview", type_="concept", description="d", path=path)
        return storage, ledger

    def test_an_archived_duplicate_does_not_make_a_name_ambiguous(self):
        """§5.1, §10 C49: archive/ yields to an active note, as in link resolution; two archived still refuse."""
        storage, ledger = self._vault()
        note = UpdateNoteUseCase(storage, ledger).execute("overview", frontmatter_patch={"title": "Acme Overview"})
        self.assertEqual(note.cid, "customers/acme/overview")
        self.assertEqual(storage.get_note("archive/initech/overview").title, "Overview")

        ScaffoldNoteUseCase(storage, ledger).execute(
            title="Overview", type_="concept", description="d", path="archive/globex/overview"
        )
        storage.delete_note("customers/acme/overview")
        with self.assertRaises(AmbiguousNoteError):
            UpdateNoteUseCase(storage, ledger).execute("overview", frontmatter_patch={"title": "X"})

    def test_aliases_must_be_single_line(self):
        """§3.1, §10 C81: a newline, carriage return or tab in an alias is refused at write time."""
        storage, ledger = InMemoryNoteStorage(), InMemoryLedger()
        uc = ScaffoldNoteUseCase(storage, ledger)
        for bad in ("high\nblood pressure", "HTN\r", "a\tb"):
            with self.subTest(alias=bad), self.assertRaises(ValueError):
                uc.execute(title="Hypertension", type_="concept", description="d", aliases=[bad])
        self.assertEqual(list(storage.list_note_cids()), [])

    def test_scaffold_frontmatter_refuses_fields_with_their_own_argument(self):
        """§5.1, §10 C81: core keys in `frontmatter` are refused, not silently overridden or left raw."""
        storage, ledger = InMemoryNoteStorage(), InMemoryLedger()
        uc = ScaffoldNoteUseCase(storage, ledger)
        values = {
            "type": "x", "title": "x", "description": "x", "status": "active",
            "tags": ["x"], "aliases": ["X"], "sources": ["raw/x.md"],
        }
        for key, value in values.items():
            with self.subTest(key=key), self.assertRaises(ValueError) as ctx:
                uc.execute(title="Core", type_="concept", description="d", frontmatter={key: value})
            self.assertIn(f"'{key}' has its own scaffold argument", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            uc.execute(title="Core", type_="concept", description="d", frontmatter={"tags": ["x"], "status": "active"})
        self.assertIn("'status', 'tags' have their own scaffold argument", str(ctx.exception))
        # Engine-owned keys keep their more specific refusal.
        with self.assertRaisesRegex(ValueError, "engine-owned"):
            uc.execute(title="Core", type_="concept", description="d", frontmatter={"generated": {}})
        self.assertEqual(list(storage.list_note_cids()), [])

        note = uc.execute(title="Custom", type_="concept", description="d", frontmatter={"owner": "x", "n": 3})
        self.assertEqual((note.frontmatter["owner"], note.frontmatter["n"]), ("x", "3"))

        with tempfile.TemporaryDirectory() as tmp:
            vault = Vault(copy_demo_vault(Path(tmp) / "demo-vault"))
            server = McpServer(vault)
            res = server.handle_tools_call(
                "vault_scaffold_note",
                {"title": "Wire", "type": "concept", "description": "d", "frontmatter": {"tags": ["x"]}},
            )
            self.assertTrue(res["isError"])
            self.assertEqual(json.loads(res["content"][0]["text"])["error"]["code"], "INVALID_ARGUMENT")
            self.assertFalse((vault.root / "wiki" / "wire.md").exists())


class TestScaffoldTakeover(unittest.TestCase):
    """§5.1, §10 C79/C80. A new note never changes what an existing link opens."""

    def _uc(self) -> tuple[ScaffoldNoteUseCase, InMemoryNoteStorage, InMemoryLedger]:
        storage, ledger = InMemoryNoteStorage(), InMemoryLedger()
        return ScaffoldNoteUseCase(storage, ledger), storage, ledger

    def test_scaffold_refuses_to_take_over_a_resolved_link(self):
        uc, storage, ledger = self._uc()
        uc.execute(title="Plan", type_="concept", description="d", path="projects/plan")
        uc.execute(title="R2", type_="concept", description="d", path="wiki/r2", body="See [[plan]].\n")
        logged = len(ledger.entries)
        with self.assertRaises(ValueError) as ctx:
            uc.execute(title="Plan", type_="concept", description="d", path="wiki/plan")
        self.assertIn("wiki/r2.md: [[plan]] opens projects/plan", str(ctx.exception))
        self.assertFalse(storage.note_exists("wiki/plan"))
        self.assertEqual(len(ledger.entries), logged)

    def test_scaffold_may_resolve_a_dead_link(self):
        uc, storage, _ = self._uc()
        uc.execute(title="Runbook", type_="guide", description="d", path="wiki/runbook", body="Next: [[missing]].\n")
        uc.execute(title="Missing", type_="guide", description="d", path="wiki/missing")
        self.assertTrue(storage.note_exists("wiki/missing"))

    def test_scaffold_after_an_archive_move_is_not_a_takeover(self):
        """The simulation's scenario: the move writes [[archive/legacy]], so a new wiki/legacy is safe."""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Vault(copy_demo_vault(Path(tmp) / "demo-vault"))
            scaffold_note(vault, "Legacy", "concept", "d", path="wiki/legacy")
            scaffold_note(vault, "Ref", "concept", "d", path="wiki/ref", body="See [[wiki/legacy]].\n")
            move_note(vault, "wiki/legacy", "archive/legacy.md", apply=True)
            self.assertIn("[[archive/legacy]]", (vault.root / "wiki/ref.md").read_text("utf-8"))
            scaffold_note(vault, "Legacy", "concept", "A new note", path="wiki/legacy")
            with VaultCache(vault) as cache:
                cache.scan()
                row = cache.get_connection().execute(
                    "SELECT target_cid FROM links WHERE source_cid = 'wiki/ref';"
                ).fetchone()
            self.assertEqual(row["target_cid"], "archive/legacy")


class TestUseCaseFacades(unittest.TestCase):
    """The read facades scan for themselves (§4.3, §9.1).

    The CLI and MCP adapters used to call `cache.scan()` before each read, a
    convention copied into six handlers. Each test warms the cache, writes a
    note behind its back, and calls the facade without scanning: the note is
    visible only if the facade scanned.
    """

    NOTE = (
        "---\ntype: concept\ntitle: Quokka Facade\ndescription: Written after the cache was warmed\n"
        "status: active\n---\n\nquokkafacade links [[epistemic-trust-tiers]].\n"
    )

    def setUp(self):
        self.tmp_dir = temp_dir(self)
        self.vault = Vault(copy_demo_vault(self.tmp_dir / "vault"))
        self.cache = VaultCache(self.vault)
        self.cache.scan()
        self.notes_before = self.cache.get_status()["total_notes"]
        (self.vault.root / "wiki" / "quokka-facade.md").write_text(self.NOTE, encoding="utf-8")

    def tearDown(self):
        self.cache.close()

    def test_search_notes_scans_first(self):
        results = search_notes(self.vault, self.cache, query="quokkafacade")
        self.assertEqual([r.cid for r in results], ["wiki/quokka-facade"])

    def test_search_notes_none_limit_means_the_default(self):
        self.assertEqual(
            [r.cid for r in search_notes(self.vault, self.cache, query="trust", limit=None)],
            [r.cid for r in search_notes(self.vault, self.cache, query="trust", limit=20)],
        )

    def test_ground_notes_scans_the_cache_it_is_given(self):
        [item] = ground_notes(self.vault, ["wiki/quokka-facade"], cache=self.cache)
        # Content comes from storage either way; links come from the cache,
        # so they are present only if this call scanned.
        self.assertEqual([link["resolved_cid"] for link in item["links"]], ["wiki/epistemic-trust-tiers"])

    def test_graph_view_scans_first(self):
        data = graph_view(self.vault, self.cache, target="wiki/quokka-facade")
        self.assertEqual(data["view"], "neighborhood")
        self.assertEqual(data["note"]["cid"], "wiki/quokka-facade")

    def test_graph_view_checks_arguments_before_scanning(self):
        with patch.object(self.cache, "scan") as scan:
            with self.assertRaises(ValueError):
                graph_view(self.vault, self.cache, view="sideways", target="wiki/quokka-facade")
            with self.assertRaises(ValueError):
                graph_view(self.vault, self.cache, view="mocs", target="wiki/quokka-facade")
            scan.assert_not_called()

    def test_vault_status_scans_first(self):
        report = vault_status(self.vault, self.cache)
        self.assertEqual(report["total_notes"], self.notes_before + 1)
        self.assertIn("wiki/quokka-facade", report["queues"]["unfiled"]["items"])

    def test_scaffold_accepts_status_aliases_and_frontmatter(self):
        """§3.1, §5.1, §5.3, §10 C81. Scaffold accepts status, aliases, and custom frontmatter in one call."""
        from cadabby.ops import scaffold_note_result

        res = scaffold_note_result(
            self.vault,
            title="Hypertension Protocol",
            type_="guide",
            description="Clinical blood pressure management",
            status="active",
            aliases=["HTN", "high blood pressure", "htn"],
            frontmatter={"owner": "cardiology", "tier": "p1", "sample_size": 6263, "hr": 0.82},
            body="# Hypertension Protocol\n\nTarget < 130/80 mmHg.\n",
            cache=self.cache,
        )
        self.assertEqual(res.cid, "wiki/hypertension-protocol")
        fm, _ = parse_frontmatter((self.vault.root / res.rel_path).read_text("utf-8"))
        self.assertEqual(fm["status"], "active")
        self.assertEqual(fm["aliases"], ["HTN", "high blood pressure"])
        self.assertEqual(fm["owner"], "cardiology")
        self.assertEqual(fm["tier"], "p1")
        self.assertEqual(fm["sample_size"], "6263")
        self.assertEqual(fm["hr"], "0.82")
        self.assertEqual([r.cid for r in search_notes(self.vault, self.cache, query="HTN")], ["wiki/hypertension-protocol"])
        [grounded] = ground_notes(self.vault, ["wiki/hypertension-protocol"], cache=self.cache)
        self.assertEqual(grounded["source_hash"], res.source_hash)

        for bad_kwargs in (
            {"status": "bogus"},
            {"aliases": [""]},
            {"aliases": ["bad\nalias"]},
            {"frontmatter": {"cid": "forged/cid"}},
            {"frontmatter": {"status": "bogus"}},
            {"frontmatter": {"title": "   "}},
            {"frontmatter": {"verified": [{"by": "agent:x"}]}},
            {"frontmatter": {"generated": {"by": "agent:x"}}},
        ):
            with self.subTest(bad=bad_kwargs), self.assertRaises(ValueError):
                scaffold_note_result(
                    self.vault,
                    title="Rejected Note",
                    type_="concept",
                    description="Should fail",
                    **bad_kwargs,
                )


if __name__ == "__main__":
    unittest.main()


class TestRefusedVerificationIsANoOp(unittest.TestCase):
    """C84 on disk: a refused attestation leaves the note's bytes and the ledger alone (§3.4)."""

    def test_a_refused_verify_writes_nothing(self):
        from cadabby.errors import VerificationRefusedError
        from cadabby.ops import verify_note
        from tests.helpers import copy_demo_vault, note_text, temp_dir, write_note

        root = copy_demo_vault(temp_dir(self) / "demo-vault")
        vault = Vault(root)
        path = write_note(
            root,
            "wiki/guessed.md",
            note_text(
                "Guessed",
                extra=["sources:", "  - raw/karpathy-llm-wiki-gist.md"],
                body="# Guessed\n\n> [!WARNING] Unverified Supplement (not attested in raw/)\n> A guess.\n",
            ),
        )
        before = path.read_bytes()
        log_before = vault.log_path.read_bytes() if vault.log_path.exists() else b""
        with self.assertRaises(VerificationRefusedError):
            verify_note(vault, "wiki/guessed", actor="agent:verifier", method="source-crosscheck")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(vault.log_path.read_bytes() if vault.log_path.exists() else b"", log_before)

    def test_verify_source_crosscheck_refuses_missing_raw_source_on_both_storages(self):
        """§3.4, §9.1, §10 C87: DiskNoteStorage and InMemoryNoteStorage both refuse missing sources under source-crosscheck."""
        from cadabby.adapters.memory_storage import InMemoryLedger, InMemoryNoteStorage
        from cadabby.errors import VerificationRefusedError
        from cadabby.ops import ScaffoldNoteUseCase, VerifyNoteUseCase, verify_note
        from tests.helpers import copy_demo_vault, note_text, temp_dir, write_note

        # 1. Disk storage
        root = copy_demo_vault(temp_dir(self) / "demo-vault")
        vault = Vault(root)
        path = write_note(
            root,
            "wiki/phantom.md",
            note_text(
                "Phantom",
                extra=["sources:", "  - raw/does-not-exist.md"],
                body="# Phantom\n\nCites a ghost source.\n",
            ),
        )
        before = path.read_bytes()
        log_before = vault.log_path.read_bytes() if vault.log_path.exists() else b""
        with self.assertRaises(VerificationRefusedError) as ctx:
            verify_note(vault, "wiki/phantom", actor="agent:verifier", method="source-crosscheck")
        self.assertIn("raw/does-not-exist.md", str(ctx.exception))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(vault.log_path.read_bytes() if vault.log_path.exists() else b"", log_before)

        # Normalized ./raw/... succeeds on disk when present.
        present_path = write_note(
            root,
            "wiki/normalized.md",
            note_text(
                "Normalized",
                extra=["sources:", "  - ./raw/karpathy-llm-wiki-gist.md"],
                body="# Normalized\n\nValid source.\n",
            ),
        )
        self.assertEqual(
            verify_note(vault, "wiki/normalized", actor="agent:verifier", method="source-crosscheck")["trust_tier"],
            "machine-confirmed",
        )
        self.assertTrue(present_path.is_file())

        # 2. In-memory storage twin
        mem = InMemoryNoteStorage()
        mem.put_source("raw/real.md", "# Real\n")
        ledger = InMemoryLedger()
        scaff = ScaffoldNoteUseCase(mem, ledger)
        scaff.execute(title="Missing Ref", type_="concept", description="d", sources=["raw/nope.md"])
        verifier = VerifyNoteUseCase(mem, ledger)
        with self.assertRaises(VerificationRefusedError) as mem_ctx:
            verifier.execute("wiki/missing-ref", actor="agent:v", method="source-crosscheck")
        self.assertIn("raw/nope.md", str(mem_ctx.exception))
        self.assertEqual(mem.get_note("wiki/missing-ref").trust_tier, "unverified")
        self.assertEqual(len(ledger.entries), 1)
        # Non-crosscheck method still succeeds on the twin.
        self.assertEqual(verifier.execute("wiki/missing-ref", actor="process:ci", method="synthetic-test").trust_tier, "machine-confirmed")

        scaff.execute(title="Present Ref", type_="concept", description="d", sources=["./raw/real.md"])
        self.assertEqual(
            verifier.execute("wiki/present-ref", actor="agent:v", method="source-crosscheck").trust_tier,
            "machine-confirmed",
        )
