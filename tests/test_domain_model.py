"""Unit tests for pure domain aggregates and in-memory hexagonal use cases."""

from __future__ import annotations

import unittest

from cadabby.adapters.memory_storage import InMemoryLedger, InMemoryNoteStorage
from cadabby.domain import Note
from cadabby.markdown import split_markdown_sections
from cadabby.errors import HumanAttestationRefusedError
from cadabby.fsutil import VaultConflictError
from cadabby.ops import (
    GroundNotesUseCase,
    ScaffoldNoteUseCase,
    UpdateNoteUseCase,
    VerifyNoteUseCase,
)


class TestDomainModel(unittest.TestCase):
    def test_note_properties_and_trust_tier(self):
        fm = {
            "type": "concept",
            "title": "Quantum Entanglement",
            "description": "Non-local correlation phenomenon",
            "status": "active",
            "tags": ["physics", "quantum"],
            "sources": ["raw/bell-1964.pdf"],
            "verified": [],
        }
        body = "# Quantum Entanglement\n\nSpooky action at a distance.\n"
        note = Note(cid="wiki/Quantum-Entanglement", rel_path="wiki/Quantum-Entanglement.md", frontmatter=fm, body=body)

        self.assertEqual(note.title, "Quantum Entanglement")
        self.assertEqual(note.type, "concept")
        self.assertEqual(note.description, "Non-local correlation phenomenon")
        self.assertEqual(note.status, "active")
        self.assertEqual(note.tags, ["physics", "quantum"])
        self.assertEqual(note.sources, ["raw/bell-1964.pdf"])
        self.assertEqual(note.trust_tier, "unverified")

        # Add attestation
        attestation, tier, already = note.add_attestation(actor="agent:claude-3.5", method="automated-check")
        self.assertFalse(already)
        self.assertEqual(tier, "machine-confirmed")
        self.assertEqual(note.trust_tier, "machine-confirmed")
        self.assertEqual(attestation["of"], note.body_hash)

        # Duplicate attestation is a no-op
        _, tier2, already2 = note.add_attestation(actor="agent:claude-3.5", method="automated-check")
        self.assertTrue(already2)
        self.assertEqual(tier2, "machine-confirmed")

        # Invalid actor format raises ValueError
        with self.assertRaises(ValueError):
            note.add_attestation(actor="invalid-actor-without-prefix")

    def test_missing_type_and_status_read_as_missing(self):
        """C40: an omitted required field is reported empty, never as an invented default.

        `type` used to read as `concept` and `status` as `draft`, so grounding
        a note lint flags as FIELD_MISSING showed a plausible, fabricated value.
        """
        note = Note(cid="wiki/Bare", rel_path="wiki/Bare.md", frontmatter={"title": "Bare"}, body="# Bare\n")
        self.assertEqual((note.type, note.status), ("", ""))
        storage = InMemoryNoteStorage([note])
        grounded = GroundNotesUseCase(storage).execute(["wiki/Bare"])
        self.assertEqual((grounded[0]["type"], grounded[0]["status"]), ("", ""))

    def test_section_replace_and_append(self):
        body = "# Title\n\nIntro\n\n## Section A\n\nOld A content\n\n## Section B\n\nB content\n"
        note = Note(cid="wiki/Demo", rel_path="wiki/Demo.md", frontmatter={"type": "concept"}, body=body)

        note.replace_section("Section A", "New A content")
        self.assertIn("## Section A\n\nNew A content", note.body)
        self.assertNotIn("Old A content", note.body)

        # Replacing with explicit "## " prefix should work identically and not duplicate hashes
        note.replace_section("## Section A", "Updated A content")
        self.assertIn("## Section A\n\nUpdated A content", note.body)
        self.assertNotIn("## ## Section A", note.body)

        # Append new section with or without "## "
        note.append_section("Section C", "C content")
        self.assertTrue(note.body.endswith("## Section C\n\nC content\n"))

        note.append_section("## Section D", "D content")
        self.assertTrue(note.body.endswith("## Section D\n\nD content\n"))
        self.assertNotIn("## ## Section D", note.body)

    def test_section_replace_with_code_fence(self):
        body = (
            "# Main Title\n\n"
            "## Code Example\n\n"
            "```markdown\n"
            "## Section Inside Code Block Should Not Match\n"
            "```\n\n"
            "## Real Section\n\n"
            "Old real content\n"
        )
        note = Note(cid="wiki/Code", rel_path="wiki/Code.md", frontmatter={"type": "concept"}, body=body)

        # Replacing real section should leave the code block intact
        note.replace_section("Real Section", "New real content")
        self.assertIn("```markdown\n## Section Inside Code Block Should Not Match\n```", note.body)
        self.assertIn("## Real Section\n\nNew real content", note.body)
        self.assertNotIn("Old real content", note.body)

        # Attempting to replace a heading that only exists inside a code block appends as a new section
        note.replace_section("Section Inside Code Block Should Not Match", "Appended content")
        self.assertTrue(note.body.endswith("## Section Inside Code Block Should Not Match\n\nAppended content\n"))

    def test_split_markdown_sections(self):
        text = "# Preamble\n\nText\n\n## Section 1\nContent 1\n\n## Section 2\nContent 2\n"
        sections = split_markdown_sections(text)
        self.assertEqual(len(sections), 3)
        self.assertEqual(sections[0][0], "")
        self.assertEqual(sections[1][0], "Section 1")
        self.assertEqual(sections[2][0], "Section 2")

    def test_frontmatter_patching(self):
        note = Note(cid="wiki/Demo", rel_path="wiki/Demo.md", frontmatter={"status": "draft", "remove_me": 123}, body="body")
        note.patch_frontmatter({"status": "active", "remove_me": None, "new_field": "hello"})
        self.assertEqual(note.status, "active")
        self.assertNotIn("remove_me", note.frontmatter)
        self.assertEqual(note.frontmatter["new_field"], "hello")


class TestByteExactSerialize(unittest.TestCase):
    """§8. An unchanged note writes back the exact text it was read from (comments, CRLF, quoting)."""

    RAW = "---\r\n# owner: legal\r\ntype: concept\r\ntitle: 'Quoted'\r\ndescription: d\r\nstatus: active\r\n---\r\n# Body\r\n"

    def test_unchanged_note_round_trips_verbatim(self):
        note = Note.from_raw("wiki/X", "wiki/X.md", self.RAW)
        self.assertEqual(note.serialize(), self.RAW)

    def test_any_change_goes_through_the_canonical_writer(self):
        note = Note.from_raw("wiki/X", "wiki/X.md", self.RAW)
        note.patch_frontmatter({"status": "evergreen"})
        out = note.serialize()
        self.assertNotIn("# owner: legal", out)
        # A CRLF note stays CRLF throughout: no line is rewritten just for its ending.
        self.assertNotIn("\n", out.replace("\r\n", ""))
        self.assertIn("status: evergreen", out)
        body_changed = Note.from_raw("wiki/X", "wiki/X.md", self.RAW)
        body_changed.body += "More.\n"
        self.assertIn("More.", body_changed.serialize())


class TestInMemoryHexagonalUseCases(unittest.TestCase):
    """Test use cases running purely in memory with zero disk I/O."""

    def setUp(self):
        self.storage = InMemoryNoteStorage()
        self.ledger = InMemoryLedger()

    def test_scaffold_update_verify_pure_in_memory(self):
        scaffold_uc = ScaffoldNoteUseCase(self.storage, self.ledger)
        update_uc = UpdateNoteUseCase(self.storage, self.ledger)
        verify_uc = VerifyNoteUseCase(self.storage, self.ledger)

        # 1. Scaffold
        note = scaffold_uc.execute(
            title="Fast Attention",
            type_="concept",
            description="IO-aware exact attention algorithm",
            tags=["attention", "gpu"],
            sources=["raw/paper.pdf"],
            body="# Fast Attention\n\nTiling and SRAM optimization.\n",
            actor="agent:scaffold-bot",
        )
        self.assertEqual(note.cid, "wiki/fast-attention")
        self.assertTrue(self.storage.note_exists("wiki/fast-attention"))
        self.assertEqual(len(self.ledger.entries), 1)

        # Scaffold duplicate raises FileExistsError
        with self.assertRaises(FileExistsError):
            scaffold_uc.execute(
                title="Fast Attention",
                type_="concept",
                description="Duplicate",
            )

        # 2. Update with OCC hash check
        initial_serialized = note.serialize()
        import hashlib
        initial_hash = hashlib.sha256(initial_serialized.encode("utf-8")).hexdigest()

        # Wrong hash raises VaultConflictError
        with self.assertRaises(VaultConflictError):
            update_uc.execute(
                cid_or_path="wiki/fast-attention",
                frontmatter_patch={"status": "evergreen"},
                expected_hash="sha256:0000000000000000000000000000000000000000000000000000000000000000",
            )

        # Correct hash succeeds
        updated_note = update_uc.execute(
            cid_or_path="wiki/fast-attention",
            frontmatter_patch={"status": "evergreen"},
            expected_hash=f"sha256:{initial_hash}",
            actor="agent:update-bot",
        )
        self.assertEqual(updated_note.status, "evergreen")
        self.assertEqual(len(self.ledger.entries), 2)

        # 3. Verify
        # A human:* attestation without interactive authorization is refused with
        # the categorical code, never PERMISSION_DENIED (C12).
        with self.assertRaises(HumanAttestationRefusedError):
            verify_uc.execute(
                cid_or_path="wiki/fast-attention",
                actor="human:alice",
                is_human_authorized=False,
            )

        # Agent attestation succeeds
        v_res = verify_uc.execute(
            cid_or_path="wiki/fast-attention",
            actor="agent:audit-bot",
            method="formal-proof",
        )
        self.assertEqual(v_res.trust_tier, "machine-confirmed")
        self.assertFalse(v_res.already_verified)
        self.assertEqual(len(self.ledger.entries), 3)

        # Check persisted note in memory has updated verified frontmatter
        persisted = self.storage.get_note("wiki/fast-attention")
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.trust_tier, "machine-confirmed")

    def test_ground_notes_pure_in_memory(self):
        # Scaffold a note in memory
        scaffold_uc = ScaffoldNoteUseCase(self.storage, self.ledger)
        scaffold_uc.execute(
            title="Transformer Architecture",
            type_="concept",
            description="Attention is all you need",
            tags=["nlp", "ai"],
            sources=["raw/vaswani2017.pdf"],
            body="# Transformer Architecture\n\nSelf-attention mechanisms.\n\n## Section 1\nDetails 1\n\n## Section 2\nDetails 2\n",
            actor="agent:scaffold-bot",
        )

        ground_uc = GroundNotesUseCase(self.storage, cache=None)
        grounded = ground_uc.execute(["wiki/transformer-architecture"])

        self.assertEqual(len(grounded), 1)
        res = grounded[0]
        self.assertEqual(res["cid"], "wiki/transformer-architecture")
        self.assertEqual(res["title"], "Transformer Architecture")
        self.assertEqual(res["type"], "concept")
        self.assertEqual(res["trust_tier"], "unverified")
        self.assertFalse(res["truncated"])
        self.assertIn("Self-attention mechanisms", res["content"])

        # Test budget truncation in memory
        grounded_budget = ground_uc.execute(["wiki/transformer-architecture"], budget_tokens=20)
        self.assertEqual(len(grounded_budget), 1)
        self.assertTrue(grounded_budget[0]["truncated"])
        self.assertIn("[truncated:", grounded_budget[0]["content"])

        # Test #section grounding in memory
        grounded_sec = ground_uc.execute(["wiki/transformer-architecture#Section 1"])
        self.assertEqual(grounded_sec[0]["section"], "Section 1")
        self.assertIn("## Section 1\nDetails 1", grounded_sec[0]["content"])
        self.assertNotIn("## Section 2", grounded_sec[0]["content"])


class TestExtractHeadings(unittest.TestCase):
    """A heading's text is on its own line; `\\s+` used to cross the newline (M17)."""

    def test_bare_hash_line_does_not_promote_the_next_line(self):
        from cadabby.markdown import extract_headings

        self.assertEqual(extract_headings("#\nnot a heading\n\n## \nalso not\n"), [])

    def test_real_headings_survive_tabs_crlf_and_closing_hashes(self):
        from cadabby.markdown import extract_headings

        body = "# One\r\n##\tTwo ##\r\ntext\n### `Three`\n"
        self.assertEqual(extract_headings(body), ["One", "Two", "Three"])

    def test_a_bare_hash_with_carriage_return_does_not_end_a_section(self):
        from cadabby.markdown import extract_markdown_section

        found = extract_markdown_section("## A\ntext\n## \r\nmore\n", "A")
        self.assertIsNotNone(found)
        self.assertIn("more", found[1])


class TestOneSectionModel(unittest.TestCase):
    """C74: replace_section finds every level-2 heading ground finds (§5.1)."""

    def test_closing_hashes_and_tabs_are_replaced_not_duplicated(self):
        from cadabby.markdown import extract_markdown_section, replace_markdown_section

        for heading_line, name in (("## Intro ##", "Intro"), ("##\tSetup", "Setup"), ("## `cfg` file", "`cfg` file")):
            with self.subTest(heading_line):
                body = f"# T\n\n{heading_line}\n\nold text\n\n## Next\n\nkeep\n"
                anchor = name.replace("`", "")
                self.assertIsNotNone(extract_markdown_section(body, anchor))
                out = replace_markdown_section(body, name, "new text")
                self.assertNotIn("old text", out)
                self.assertEqual(out.count("new text"), 1)
                self.assertIn(heading_line + "\n", out, "the heading line is kept as written")
                self.assertEqual(out.count("## "), body.count("## "))
                self.assertIn("keep", out)

    def test_matching_is_exact_after_cleaning(self):
        from cadabby.markdown import replace_markdown_section

        body = "## Intro\n\nold\n"
        out = replace_markdown_section(body, "intro", "new")
        self.assertIn("old", out, "a differently cased heading is a different section")
        self.assertIn("## intro\n\nnew", out)


class TestNoteAggregateInvariants(unittest.TestCase):
    """C77: engine-owned fields are guarded by the aggregate itself (§3.4)."""

    def test_patch_frontmatter_refuses_engine_owned_fields(self):
        note = Note.new(cid="wiki/n", rel_path="wiki/n.md", type_="concept", title="N", description="d", actor="agent:a")
        with self.assertRaises(HumanAttestationRefusedError):
            note.patch_frontmatter({"verified": [{"by": "human:mallory", "at": "2026-01-01T00:00:00Z", "of": "x"}]})
        for field in ("verified", "generated"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                note.patch_frontmatter({field: None})
        self.assertEqual(note.verified, [])
        self.assertEqual(note.generated["by"], "agent:a")

    def test_new_notes_are_draft_unverified_and_attributed(self):
        note = Note.new(cid="wiki/n", rel_path="wiki/n.md", type_="concept", title="N", description="d",
                        actor="agent:a", at_iso="2026-01-02T03:04:05Z")
        self.assertEqual((note.status, note.trust_tier, note.body), ("draft", "unverified", "# N\n\n"))
        self.assertEqual(note.generated, {"by": "agent:a", "at": "2026-01-02T03:04:05Z"})


if __name__ == "__main__":
    unittest.main()


class TestMachineAttestationGuard(unittest.TestCase):
    """C84: a machine attestation may not contradict the note it signs (§3.4).

    The librarian skill said so for releases; the engine stamped anyway, so a
    verifier sweeping `agent_payable` debt re-confirmed unattested text.
    """

    CALLOUT = "> [!WARNING] Unverified Supplement (not attested in raw/)\n> Extrapolated to 1M tokens.\n"

    def _note(self, body: str, *, sources: bool = True) -> Note:
        src = "sources:\n  - raw/paper.md\n" if sources else ""
        text = f"---\ntype: concept\ntitle: N\ndescription: d\nstatus: active\n{src}---\n# N\n\n{body}"
        return Note.from_raw("wiki/n", "wiki/n.md", text)

    def test_a_supplement_callout_refuses_every_machine_method(self):
        from cadabby.errors import VerificationRefusedError, classify

        for actor in ("agent:verifier", "process:ci"):
            for method in ("source-crosscheck", "automated-check", "synthetic-test"):
                with self.subTest(actor=actor, method=method):
                    note = self._note("Grounded claim.\n\n" + self.CALLOUT)
                    with self.assertRaises(VerificationRefusedError) as ctx:
                        note.add_attestation(actor=actor, method=method)
                    self.assertIn("line 5", str(ctx.exception))
                    self.assertEqual(classify(ctx.exception).code, "VERIFICATION_REFUSED")
                    self.assertFalse(classify(ctx.exception).retryable)
                    self.assertEqual(note.trust_tier, "unverified")
        for variant in ("> [!warning]- unverified supplement", ">[!WARNING]+ Unverified Supplement: guess"):
            with self.subTest(variant=variant), self.assertRaises(VerificationRefusedError):
                self._note(variant + "\n").add_attestation(actor="agent:a")
        # A person may vouch for anything (§3.5).
        _, tier, _ = self._note(self.CALLOUT).add_attestation(actor="human:owner")
        self.assertEqual(tier, "human-reviewed")

    def test_a_fenced_or_unquoted_callout_is_not_a_callout(self):
        documented = "How to fence a guess:\n\n````markdown\n" + self.CALLOUT + "````\n"
        prose = "Write `[!WARNING] Unverified Supplement` callouts for guesses.\n"
        for body in (documented, prose):
            with self.subTest(body=body[:20]):
                _, tier, _ = self._note(body).add_attestation(actor="agent:a", method="source-crosscheck")
                self.assertEqual(tier, "machine-confirmed")

    def test_source_crosscheck_needs_sources(self):
        from cadabby.errors import VerificationRefusedError

        with self.assertRaises(VerificationRefusedError) as ctx:
            self._note("Claim.\n", sources=False).add_attestation(actor="agent:a", method="source-crosscheck")
        self.assertIn("sources:", str(ctx.exception))
        # A CI test of an unsourced runbook claims no source check.
        _, tier, _ = self._note("Claim.\n", sources=False).add_attestation(actor="process:ci", method="synthetic-test")
        self.assertEqual(tier, "machine-confirmed")

    def test_source_crosscheck_refuses_missing_and_invalid_raw_sources(self):
        """§3.4, §10 C87: when existing_sources is known, source-crosscheck requires every entry to resolve in raw/."""
        from cadabby.errors import VerificationRefusedError

        present = frozenset({"raw/paper.md"})
        for bad_source in ("raw/missing.md", "raw/../wiki/escape.md", "raw/.hidden.md", "   "):
            text = (
                "---\ntype: concept\ntitle: N\ndescription: d\nstatus: active\n"
                f"sources:\n  - {bad_source!r}\n---\n# N\n\nClaim.\n"
            )
            note = Note.from_raw("wiki/n", "wiki/n.md", text)
            with self.subTest(bad_source=bad_source):
                with self.assertRaises(VerificationRefusedError) as ctx:
                    note.add_attestation(actor="agent:a", method="source-crosscheck", existing_sources=present)
                self.assertIn("do not exist in raw/", str(ctx.exception))
                self.assertEqual(note.trust_tier, "unverified")
                # An explicit non-crosscheck method does not claim raw/ checking.
                _, tier, _ = note.add_attestation(actor="process:ci", method="synthetic-test", existing_sources=present)
                self.assertEqual(tier, "machine-confirmed")

        # `./raw/paper.md` normalizes to `raw/paper.md` matching Gate 4 / C33.
        dot_slash = Note.from_raw(
            "wiki/ok",
            "wiki/ok.md",
            "---\ntype: concept\ntitle: Ok\ndescription: d\nstatus: active\nsources:\n  - ./raw/paper.md\n---\n# Ok\n",
        )
        _, tier, _ = dot_slash.add_attestation(actor="agent:a", method="source-crosscheck", existing_sources=present)
        self.assertEqual(tier, "machine-confirmed")
