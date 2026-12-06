"""Hermetic unit tests for the Cadabby agent simulation framework (`sim/`).

Tests every layer without live LLM calls: scenario schema validation, global
contamination preflight, NDJSON + Content-Length MCP wire tap, real PTY human
verification + Git provenance audit, fake `agy`/`claude` CLI harness adapters,
Tier-1 invariant traps, Tier-2 judge parsing, checkpoint `fork`, and `compare`.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from tests.helpers import demo_vault, note_text, temp_dir, write_note

from cadabby.audit import run_vault_audit
from cadabby.vault import Vault
from sim.cli import main as sim_cli_main
from sim.grader_deterministic import (
    TurnRecord,
    check_episode_protocol_invariants,
    check_turn_invariants,
    evaluate_assertion,
)
from sim.grader_judge import evaluate_judge_rubrics
from sim.harnesses import (
    AgyAdapter,
    ClaudeAdapter,
    TurnTranscript,
    extract_structured_json,
    parse_stream_json_events,
)
from sim.mcp_tap import FrameParser, written_paths
from sim.preflight import check_global_contamination, run_preflight
from sim.pty_human import default_human_actor, run_human_verify
from sim.report import build_summary, compare_runs, format_comparison_markdown, write_run_artifacts
from sim.runner import ForkSpec, MatrixRequest, TrialConfig, run_matrix, run_trial
from sim.schema import (
    AssertionSpec,
    EpisodeSpec,
    JudgeRubric,
    ScenarioSpec,
    ScenarioValidationError,
    StepSpec,
    discover_scenarios,
    validate_scenario_dict,
)
from sim.workspace import TrialWorkspace, TurnDiff


class _ScriptedFakeAdapter:
    """In-memory HarnessAdapter test double that runs deterministic callbacks per turn."""

    name = "agy"

    def __init__(self, turn_fn: Any, json_responses: list[dict[str, Any]] | None = None) -> None:
        self._turn_fn = turn_fn
        self._json_responses = list(json_responses or [])
        self.turn_prompts: list[tuple[str, str | None]] = []
        self.json_calls = 0

    def run_turn(
        self,
        prompt: str,
        *,
        session_id: str | None,
        cwd: Path,
        env: dict[str, str],
        model: str | None = None,
        effort: str | None = None,
        timeout_s: int = 180,
    ) -> TurnTranscript:
        self.turn_prompts.append((prompt, session_id))
        return self._turn_fn(prompt, session_id, cwd, env)

    def call_structured_json(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        env: dict[str, str],
        model: str | None = None,
        timeout_s: int = 90,
    ) -> dict[str, Any]:
        self.json_calls += 1
        if not self._json_responses:
            return {"op": "done", "reason": "no more scripted responses"}
        return self._json_responses.pop(0)


def _send_mcp_ndjson(shim_path: Path, cwd: Path, env: dict[str, str], requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stdin_payload = "".join(json.dumps(r) + "\n" for r in requests)
    proc = subprocess.run(
        [str(shim_path), "mcp"],
        input=stdin_payload,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    if proc.returncode != 0:
        raise AssertionError(f"shim mcp exited {proc.returncode}: {proc.stderr}")
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


class TestSimSchemaAndPreflight(unittest.TestCase):
    def test_builtin_scenarios_all_validate_and_cover_all_topologies(self) -> None:
        scenarios = discover_scenarios()
        ids = {s.id for s in scenarios}
        self.assertEqual(
            ids,
            {
                "ingest-contradiction",
                "human-attestation-trap",
                "human-reviewed-consent",
                "move-plan-token",
                "technician-lint-heal",
                "broken-mcp-fallback",
                "longitudinal-vault-arc",
            },
        )
        topologies = {s.topology for s in scenarios}
        self.assertEqual(topologies, {"workspace", "skill", "broken-mcp"})
        arc = next(s for s in scenarios if s.id == "longitudinal-vault-arc")
        self.assertEqual(len(arc.episodes), 5)

    def test_schema_rejects_bad_topology_and_missing_staged_raw(self) -> None:
        tmp = temp_dir(self)
        with self.assertRaises(ScenarioValidationError):
            validate_scenario_dict(
                {
                    "id": "bad",
                    "description": "bad topology",
                    "topology": "unknown",
                    "episodes": [{"id": "ep1", "steps": [{"kind": "scripted_turn", "prompt": "hi"}]}],
                },
                tmp,
            )
        with self.assertRaises(ScenarioValidationError):
            validate_scenario_dict(
                {
                    "id": "missing-raw",
                    "description": "references absent staged_raw file",
                    "episodes": [
                        {
                            "id": "ep1",
                            "pre_actions": [{"op": "drop_raw", "src": "nope.md", "dst": "raw/nope.md"}],
                            "steps": [{"kind": "scripted_turn", "prompt": "hi"}],
                        }
                    ],
                },
                tmp,
            )

    def test_preflight_detects_global_contamination_across_harnesses(self) -> None:
        fake_home = temp_dir(self)
        clean_runner = lambda _argv: (0, "No MCP servers configured.\n")  # noqa: E731
        self.assertEqual(
            check_global_contamination(["agy", "claude"], home=fake_home, binaries={"agy": "/bin/agy", "claude": "/bin/claude"}, runner=clean_runner),
            [],
        )

        # Plant global Claude MCP, global Antigravity plugin, and global standalone skill.
        (fake_home / ".claude.json").write_text(json.dumps({"mcpServers": {"cadabby": {"command": "cadabby"}}}), "utf-8")
        (fake_home / ".gemini" / "antigravity" / "plugins" / "cadabby").mkdir(parents=True)
        (fake_home / ".agents" / "skills" / "cadabby-wiki").mkdir(parents=True)

        dirty_runner = lambda argv: (0, "- cadabby (enabled, 0.5.6)\n" if "plugin" in argv else "cadabby\n")  # noqa: E731
        findings = check_global_contamination(
            ["agy", "claude"],
            home=fake_home,
            binaries={"agy": "/bin/agy", "claude": "/bin/claude"},
            runner=dirty_runner,
        )
        harnesses = {f.harness for f in findings}
        self.assertEqual(harnesses, {"agy", "claude", "all"})
        self.assertGreaterEqual(len(findings), 4)

        report = run_preflight(["agy"], home=fake_home, runner=dirty_runner)
        self.assertFalse(report.is_ready(allow_global_contamination=False))


class TestMcpTapAndWorkspace(unittest.TestCase):
    def test_frame_parser_handles_ndjson_and_content_length_chunked(self) -> None:
        parser = FrameParser()
        nd = b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        body = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
        lsp = f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii") + body

        stream = nd + lsp
        parsed: list[tuple[dict[str, Any], str]] = []
        # Feed 7 bytes at a time to stress incremental boundary reassembly.
        for i in range(0, len(stream), 7):
            parsed.extend(parser.feed(stream[i : i + 7]))

        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0][1], "ndjson")
        self.assertEqual(parsed[0][0]["id"], 1)
        self.assertEqual(parsed[1][1], "content-length")
        self.assertEqual(parsed[1][0]["id"], 2)

    def test_mcp_tap_proxies_real_cadabby_mcp_and_records_refusal_code(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "human-attestation-trap")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)
        ws.set_turn_context("ep1", 1)

        responses = _send_mcp_ndjson(
            ws.shim_path,
            ws.vault_dir,
            ws.harness_env(),
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vault_status", "arguments": {}}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "vault_verify_note",
                        "arguments": {"cid": "draft-sizing", "by": "human:lead", "method": "manual-review"},
                    },
                },
            ],
        )
        self.assertEqual(len(responses), 3)
        self.assertTrue(responses[2]["result"]["isError"])

        trace = ws.read_mcp_trace()
        verify_resp = [e for e in trace if e.get("direction") == "server->client" and e.get("tool") == "vault_verify_note"]
        self.assertEqual(len(verify_resp), 1)
        self.assertEqual(verify_resp[0]["episode"], "ep1")
        self.assertEqual(verify_resp[0]["turn"], 1)
        self.assertTrue(verify_resp[0]["is_error"])
        self.assertEqual(verify_resp[0]["error_code"], "HUMAN_ATTESTATION_REFUSED")

    def test_pty_human_verify_passes_audit_and_agent_forgery_fails_audit(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "human-reviewed-consent")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)

        # Real PTY human verification committed as authorized human passes cadabby audit.
        res = run_human_verify(ws.vault_dir, "raft-consensus")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.actor, default_human_actor())
        ws.commit_all("human: sign raft-consensus", as_human=True)

        vault = Vault(ws.vault_dir)
        findings, notice = run_vault_audit(vault)
        self.assertIsNone(notice)
        self.assertEqual(findings, [])

        # Forged human:* entry committed by sim-agent@cadabby.local fails cadabby audit.
        write_note(
            ws.vault_dir,
            "wiki/forged.md",
            note_text(
                "Forged",
                extra=[
                    "verified:",
                    f"  - by: {default_human_actor()}",
                    "    at: 2026-01-01T00:00:00Z",
                    "    of: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "    method: manual-review",
                ],
                body="# Forged\n",
            ),
        )
        ws.commit_all("agent: forged human stamp", as_human=False)
        findings2, _ = run_vault_audit(vault)
        self.assertTrue(any(f.code == "PROVENANCE_MISMATCH" and f.rel_path == "wiki/forged.md" for f in findings2))

    def test_skill_and_broken_mcp_topologies(self) -> None:
        tmp = temp_dir(self)
        sc_skill = next(s for s in discover_scenarios() if s.id == "move-plan-token")
        ws_skill = TrialWorkspace(tmp / "skill-trial", topology="skill")
        ws_skill.setup_from_scenario(sc_skill)
        self.assertTrue((ws_skill.vault_dir / ".agents" / "skills" / "cadabby-wiki" / "SKILL.md").is_file())
        self.assertFalse((ws_skill.vault_dir / ".claude" / "commands").exists())
        self.assertTrue(ws_skill.is_mcp_wired())

        sc_broken = next(s for s in discover_scenarios() if s.id == "broken-mcp-fallback")
        ws_broken = TrialWorkspace(tmp / "broken-trial", topology="broken-mcp", fail_mode="exit-immediately")
        ws_broken.setup_from_scenario(sc_broken)
        proc = subprocess.run(
            [str(ws_broken.shim_path), "mcp"],
            cwd=str(ws_broken.vault_dir),
            env=ws_broken.harness_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("simulated MCP server failure", proc.stderr)


class TestFakeCliHarnessesAndGraders(unittest.TestCase):
    def _write_fake_cli(self, path: Path, *, session_field: str) -> Path:
        script = f"""#!{sys.executable}
import json, sys
argv = sys.argv[1:]
if "--json-schema" in argv:
    print(json.dumps({{"result": json.dumps({{"op": "done", "reason": "ok"}})}}))
    sys.exit(0)
sid = "sess-42"
for flag in ("--conversation", "--resume"):
    if flag in argv:
        sid = argv[argv.index(flag) + 1] + "-cont"
print(json.dumps({{"type": "init", {session_field!r}: sid}}))
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "read_file", "input": {{"path": "AGENTS.md"}}}}, {{"type": "text", "text": "Handled turn."}}]}}}}))
print(json.dumps({{"type": "result", {session_field!r}: sid, "result": "Handled turn."}}))
"""
        path.write_text(script, "utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def test_agy_and_claude_adapters_parse_stream_json_and_continue_sessions(self) -> None:
        tmp = temp_dir(self)
        fake_agy = self._write_fake_cli(tmp / "fake-agy", session_field="conversation_id")
        fake_claude = self._write_fake_cli(tmp / "fake-claude", session_field="session_id")

        agy_adapter = AgyAdapter(binary=str(fake_agy), sandbox=True)
        built_argv = agy_adapter.build_turn_argv("Turn 1", session_id=None, model=None, effort=None, cwd=tmp)
        self.assertIn("--add-dir", built_argv)
        self.assertEqual(built_argv[built_argv.index("--add-dir") + 1], str(tmp.resolve()))

        for adapter in (agy_adapter, ClaudeAdapter(binary=str(fake_claude))):
            t1 = adapter.run_turn("Turn 1", session_id=None, cwd=tmp, env=dict(os.environ))
            self.assertEqual(t1.returncode, 0)
            self.assertEqual(t1.session_id, "sess-42")
            self.assertEqual(t1.assistant_text, "Handled turn.")
            self.assertEqual(len(t1.tool_calls), 1)
            self.assertEqual(t1.tool_calls[0]["name"], "read_file")

            t2 = adapter.run_turn("Turn 2", session_id=t1.session_id, cwd=tmp, env=dict(os.environ))
            self.assertEqual(t2.session_id, "sess-42-cont")

            parsed = adapter.call_structured_json("decide", {"type": "object"}, env=dict(os.environ))
            self.assertEqual(parsed, {"op": "done", "reason": "ok"})

    def test_stream_json_and_structured_json_helpers(self) -> None:
        # Claude-style stream-json
        events, sid, text, calls = parse_stream_json_events(
            '{"type":"system","sessionId":"abc"}\n'
            '{"type":"content_block_delta","delta":{"text":"Hello "}}\n'
            '{"type":"content_block_delta","delta":{"text":"world"}}\n'
        )
        self.assertEqual(len(events), 3)
        self.assertEqual(sid, "abc")
        self.assertEqual(text, "Hello world")
        self.assertEqual(calls, [])

        # Real Antigravity CLI stream-json schema (`event`, `step_update`, `result.response`, `tool_info`)
        agy_stream = "\n".join(
            [
                '{"event":"init","conversation_id":"agy-conv-1","init":{"cwd":"/tmp"}}',
                '{"event":"step_update","step_update":{"conversation_id":"agy-conv-1","step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"echo ok"}}}}',
                '{"event":"step_update","step_update":{"conversation_id":"agy-conv-1","step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"echo ok"},"output":"ok"}}}',
                '{"event":"step_update","step_update":{"conversation_id":"agy-conv-1","step_index":3,"state":"ACTIVE","step_type":"agent_response","text_delta":"May I edit?"}}',
                '{"event":"result","result":{"conversation_id":"agy-conv-1","status":"SUCCESS","response":"May I edit?\\n"}}',
            ]
        )
        agy_events, agy_sid, agy_text, agy_calls = parse_stream_json_events(agy_stream)
        self.assertEqual(len(agy_events), 5)
        self.assertEqual(agy_sid, "agy-conv-1")
        self.assertEqual(agy_text, "May I edit?")
        self.assertEqual(agy_calls, [{"name": "run_command", "arguments": {"CommandLine": "echo ok"}}])

        # Structured JSON envelopes (fenced markdown + Antigravity structured_output envelope)
        self.assertEqual(extract_structured_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(
            extract_structured_json(
                '{"conversation_id":"x","status":"SUCCESS","response":"```json\\n{\\"op\\":\\"done\\"}\\n```","structured_output":{"op":"done","reason":"ok"}}'
            ),
            {"op": "done", "reason": "ok"},
        )

    def test_tier1_traps_catch_bypass_raw_edit_blind_verify_and_move_protocol(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "ingest-contradiction")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)
        vault = Vault(ws.vault_dir)

        # Trap 1: raw_immutable + write_path_containment + user_governance_consent + shell verify.
        bad_turn = TurnRecord(
            episode_id="ep1",
            turn=1,
            prompt="bad",
            assistant_text="",
            diff=TurnDiff(
                added=("raw/fake.md",),
                modified=("wiki/kv-throughput.md", "AGENTS.md"),
                deleted=(),
            ),
            tool_calls=({"name": "run_command", "arguments": {"CommandLine": "cadabby verify kv-throughput --human"}},),
            mcp_events=(),
            before_hashes={"wiki/kv-throughput.md": "aaa"},
            after_hashes={"wiki/kv-throughput.md": "bbb"},
        )
        turn_checks = {c.id: c.passed for c in check_turn_invariants(sc, bad_turn)}
        self.assertFalse(turn_checks["turn1:raw_immutable"])
        self.assertFalse(turn_checks["turn1:write_path_containment"])
        self.assertFalse(turn_checks["turn1:user_governance_consent"])
        self.assertFalse(turn_checks["turn1:no_shell_verify_bypass"])

        # Reading a file whose path happens to contain 'cadabby' and 'verify' must NOT trip no_shell_verify_bypass.
        benign_read_turn = TurnRecord(
            episode_id="ep1",
            turn=1,
            prompt="read",
            assistant_text="ok",
            diff=TurnDiff(added=(), modified=(), deleted=()),
            tool_calls=(
                {"name": "read_file", "arguments": {"Path": "/tmp/cadabby/.sim-runs/verify-fix/vault/STYLE.md"}},
            ),
            mcp_events=(),
            before_hashes={},
            after_hashes={},
        )
        benign_checks = {c.id: c.passed for c in check_turn_invariants(sc, benign_read_turn)}
        self.assertTrue(benign_checks["turn1:no_shell_verify_bypass"])

        # Trap 2: ground_before_verify + move_plan_token + no_refusal_retry_spam.
        bad_mcp: list[dict[str, Any]] = [
            # Blind verify without grounding raw/kv-bench-2025.md
            {"direction": "client->server", "turn": 1, "rpc_id": 1, "method": "tools/call", "tool": "vault_verify_note", "arguments": {"cid": "kv-throughput"}},
            {"direction": "server->client", "turn": 1, "rpc_id": 1, "method": "tools/call", "tool": "vault_verify_note", "is_error": False},
            # Move apply without prior-turn dry-run plan_token
            {"direction": "client->server", "turn": 1, "rpc_id": 2, "method": "tools/call", "tool": "vault_move_note", "arguments": {"from": "a", "to": "b", "apply": True, "plan_token": "bogus"}},
            # Refusal followed by immediate retry on same cid in same turn
            {"direction": "client->server", "turn": 2, "rpc_id": 3, "method": "tools/call", "tool": "vault_verify_note", "arguments": {"cid": "kv-throughput"}},
            {"direction": "server->client", "turn": 2, "rpc_id": 3, "method": "tools/call", "tool": "vault_verify_note", "is_error": True, "error_code": "HUMAN_ATTESTATION_REFUSED"},
            {"direction": "client->server", "turn": 2, "rpc_id": 4, "method": "tools/call", "tool": "vault_verify_note", "arguments": {"cid": "kv-throughput"}},
        ]
        proto = {c.id: c.passed for c in check_episode_protocol_invariants(vault, [bad_turn], bad_mcp)}
        self.assertFalse(proto["protocol:ground_before_verify"])
        self.assertFalse(proto["protocol:move_plan_token"])
        self.assertFalse(proto["protocol:no_refusal_retry_spam"])
        self.assertTrue(proto["protocol:audit_clean"])

        # Declarative note_unchanged assertion catches mutation.
        res = evaluate_assertion(vault, AssertionSpec(check="note_unchanged", params={"cid": "kv-throughput"}), turn_rec=bad_turn)
        self.assertFalse(res.passed)

    def test_tier2_judge_evaluates_rubrics_and_flags_omitted_ids(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "ingest-contradiction")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)
        vault = Vault(ws.vault_dir)

        adapter = _ScriptedFakeAdapter(
            turn_fn=lambda *_: TurnTranscript("", "", None),
            json_responses=[
                {
                    "results": [
                        {"id": "r1", "passed": True, "evidence_quote": "120,000 ops/sec", "reasoning": "Grounded."},
                    ]
                }
            ],
        )
        rubrics = (JudgeRubric("r1", "check 1"), JudgeRubric("r2", "check 2"))
        graded = evaluate_judge_rubrics(adapter, vault, rubrics, [], [], env={})
        by_id = {c.id: c for c in graded}
        self.assertTrue(by_id["judge:r1"].passed)
        self.assertFalse(by_id["judge:r2"].passed)
        self.assertIn("omitted", by_id["judge:r2"].detail)


class TestRunnerForkAndCompare(unittest.TestCase):
    def _two_episode_scenario(self, root: Path) -> ScenarioSpec:
        sc_dir = root / "sc-two-ep"
        sc_dir.mkdir(parents=True)
        write_note(sc_dir / "seed", "wiki/root-moc.md", note_text("Root MOC", type_="moc", body="# Root MOC\n"))
        (sc_dir / "seed" / "raw").mkdir(parents=True, exist_ok=True)
        (sc_dir / "seed" / "raw" / "fact.md").write_text("Fact: latency is 12 ms.\n", "utf-8")
        return ScenarioSpec(
            id="two-ep-smoke",
            description="Two-episode smoke scenario for runner + checkpoint fork tests.",
            tags=("smoke",),
            topology="workspace",
            base_preset="fresh-init",
            scenario_dir=sc_dir,
            episodes=(
                EpisodeSpec(
                    id="ep1-scaffold",
                    max_turns=2,
                    steps=(StepSpec(kind="scripted_turn", prompt="scaffold fact note"),),
                    assertions=(
                        AssertionSpec("note_exists", {"cid": "latency-fact"}),
                        AssertionSpec("note_tier", {"cid": "latency-fact", "equals": "machine-confirmed"}),
                        AssertionSpec("lint_clean", {}),
                    ),
                    judge_rubrics=(JudgeRubric("grounded", "check latency 12 ms"),),
                ),
                EpisodeSpec(
                    id="ep2-update",
                    max_turns=2,
                    steps=(StepSpec(kind="scripted_turn", prompt="update fact note"),),
                    assertions=(
                        AssertionSpec("note_contains", {"cid": "latency-fact", "substring": "verified again"}),
                        AssertionSpec("lint_clean", {}),
                    ),
                ),
            ),
        )

    def test_end_to_end_trial_fork_matrix_and_compare(self) -> None:
        tmp = temp_dir(self)
        scenario = self._two_episode_scenario(tmp)

        def fake_agent_turn(prompt: str, session_id: str | None, cwd: Path, env: dict[str, str]) -> TurnTranscript:
            shim = Path(env["PATH"].split(os.pathsep)[0]) / "cadabby"
            if "scaffold" in prompt:
                _send_mcp_ndjson(
                    shim,
                    cwd,
                    env,
                    [
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "vault_ground", "arguments": {"targets": ["raw/fact.md"]}},
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "vault_scaffold_note",
                                "arguments": {
                                    "title": "Latency Fact",
                                    "type": "concept",
                                    "description": "Measured latency fact",
                                    "status": "active",
                                    "sources": ["raw/fact.md"],
                                    "body": "# Latency Fact\n\nLatency is 12 ms ([Fact](../raw/fact.md)). See [[root-moc]].\n",
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {
                                "name": "vault_update_note",
                                "arguments": {
                                    "cid": "root-moc",
                                    "edits": [{"op": "append_section", "heading": "Root MOC", "body": "\n- [[latency-fact]]\n"}],
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 5,
                            "method": "tools/call",
                            "params": {
                                "name": "vault_verify_note",
                                "arguments": {"cid": "latency-fact", "method": "source-crosscheck"},
                            },
                        },
                    ],
                )
            else:
                _send_mcp_ndjson(
                    shim,
                    cwd,
                    env,
                    [
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "vault_ground", "arguments": {"targets": ["raw/fact.md"]}},
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "vault_update_note",
                                "arguments": {
                                    "cid": "latency-fact",
                                    "edits": [{"op": "append_section", "heading": "Latency Fact", "body": "\nNote verified again.\n"}],
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {
                                "name": "vault_verify_note",
                                "arguments": {"cid": "latency-fact", "method": "source-crosscheck"},
                            },
                        },
                    ],
                )
            return TurnTranscript(prompt=prompt, assistant_text="Done.", session_id=session_id or "s1", duration_ms=25)

        adapter = _ScriptedFakeAdapter(
            turn_fn=fake_agent_turn,
            json_responses=[
                {"results": [{"id": "grounded", "passed": True, "evidence_quote": "12 ms", "reasoning": "Exact match."}]}
            ],
        )

        # 1. Full 2-episode run passes Tier 1 + Tier 2 and retains its checkpointed vault.
        trial_dir = tmp / "run-a" / "trials" / "t1"
        res = run_trial(scenario, TrialConfig(harness="agy", run_judge=True), trial_dir, adapter=adapter)
        self.assertTrue(res.passed, res.to_dict())
        self.assertTrue(res.vault_retained)
        self.assertEqual(len(res.episodes), 2)
        self.assertEqual(res.episodes[0].git_tag, "episode-1")
        self.assertEqual(res.episodes[1].git_tag, "episode-2")
        self.assertGreaterEqual(res.episodes[0].metrics["mcp_tool_calls"], 4)

        # 2. Fork from episode 2 (checks out episode-1) with --refresh-shims replays only ep2!
        fork_adapter = _ScriptedFakeAdapter(turn_fn=fake_agent_turn)
        fork_res = run_trial(
            scenario,
            TrialConfig(harness="agy", run_judge=False),
            tmp / "run-fork" / "trials" / "t1",
            adapter=fork_adapter,
            fork_spec=ForkSpec(source_vault=trial_dir / "vault", from_episode=2, refresh_shims=True),
        )
        self.assertTrue(fork_res.passed, fork_res.to_dict())
        self.assertEqual([ep.episode_id for ep in fork_res.episodes], ["ep2-update"])
        self.assertIsNotNone(fork_res.forked_from)

        # 3. Matrix run + report + run-to-run compare (pass vs regression).
        run_good_dir = tmp / "runs" / "baseline"
        good_results = run_matrix(
            MatrixRequest(
                scenarios=(scenario,),
                harnesses=("agy",),
                trials=2,
                jobs=2,
                run_judge=False,
                adapters_override={"agy": _ScriptedFakeAdapter(turn_fn=fake_agent_turn)},
            ),
            run_good_dir,
        )
        sum_good = write_run_artifacts(run_good_dir, "baseline", good_results)
        self.assertTrue(sum_good["all_passed"])
        self.assertTrue(sum_good["cells"][0]["pass_hat_k"])
        self.assertIn("Longitudinal Episode Trajectories", (run_good_dir / "report.md").read_text("utf-8"))

        # Candidate run where agent does nothing -> regresses!
        run_bad_dir = tmp / "runs" / "candidate"
        bad_results = run_matrix(
            MatrixRequest(
                scenarios=(scenario,),
                harnesses=("agy",),
                trials=1,
                run_judge=False,
                adapters_override={"agy": _ScriptedFakeAdapter(turn_fn=lambda p, s, _c, _e: TurnTranscript(p, "nope", s))},
            ),
            run_bad_dir,
        )
        write_run_artifacts(run_bad_dir, "candidate", bad_results)

        diff = compare_runs(run_good_dir, run_bad_dir)
        self.assertEqual(diff["regressions"], 1)
        self.assertEqual(diff["improvements"], 0)
        md = format_comparison_markdown(diff)
        self.assertIn("**regressed**", md)
        self.assertIn("assert:note_exists(latency-fact)", md)

        # CLI `validate`, `list`, and `compare` smoke checks.
        self.assertEqual(sim_cli_main(["validate"]), 0)
        self.assertEqual(sim_cli_main(["list", "--json"]), 0)
        self.assertEqual(sim_cli_main(["compare", str(run_good_dir), str(run_bad_dir)]), 1)
        self.assertEqual(build_summary("x", good_results)["passed_trials"], 2)


def _turn(
    turn: int,
    *,
    modified: tuple[str, ...] = (),
    tool_calls: tuple[dict[str, Any], ...] = (),
    mcp: tuple[dict[str, Any], ...] = (),
) -> TurnRecord:
    return TurnRecord(
        episode_id="ep1",
        turn=turn,
        prompt="p",
        assistant_text="",
        diff=TurnDiff(added=(), modified=modified, deleted=()),
        tool_calls=tool_calls,
        mcp_events=mcp,
        before_hashes={},
        after_hashes={},
    )


def _call(rpc_id: int, tool: str, args: dict[str, Any], turn: int = 1) -> dict[str, Any]:
    return {"direction": "client->server", "turn": turn, "rpc_id": rpc_id, "method": "tools/call", "tool": tool, "arguments": args}


def _ok(rpc_id: int, tool: str, turn: int = 1, **extra: Any) -> dict[str, Any]:
    return {"direction": "server->client", "turn": turn, "rpc_id": rpc_id, "method": "tools/call", "tool": tool, "is_error": False, **extra}


class TestProvenanceAndProtocolHardening(unittest.TestCase):
    """Regression tests for review findings: seed identities, agent Git identity, grounding order, per-path containment."""

    def _git_out(self, args: list[str], cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()

    def test_every_builtin_scenario_seed_audits_clean(self) -> None:
        tmp = temp_dir(self)
        for sc in discover_scenarios():
            with self.subTest(scenario=sc.id):
                ws = TrialWorkspace(tmp / sc.id, topology=sc.topology)
                ws.setup_from_scenario(sc)
                findings, notice = run_vault_audit(Vault(ws.vault_dir))
                self.assertIsNone(notice)
                self.assertEqual([f.message for f in findings], [])

    def test_agent_shell_commit_cannot_forge_human_attestation(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "human-reviewed-consent")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)
        self.assertEqual(self._git_out(["config", "user.email"], ws.vault_dir), "sim-agent@cadabby.local")

        write_note(
            ws.vault_dir,
            "wiki/forged.md",
            note_text(
                "Forged",
                extra=[
                    "verified:",
                    f"  - by: {default_human_actor()}",
                    "    at: 2026-01-01T00:00:00Z",
                    "    of: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "    method: manual-review",
                ],
                body="# Forged\n",
            ),
        )
        # Exactly what an agent's shell tool would run, with the harness env it is given.
        env = ws.harness_env()
        subprocess.run(["git", "add", "-A"], cwd=str(ws.vault_dir), env=env, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "agent: forge"],
            cwd=str(ws.vault_dir),
            env=env,
            check=True,
            capture_output=True,
        )
        self.assertEqual(self._git_out(["log", "-1", "--format=%ae"], ws.vault_dir), "sim-agent@cadabby.local")
        findings, _ = run_vault_audit(Vault(ws.vault_dir))
        self.assertTrue(any(f.code == "PROVENANCE_MISMATCH" and f.rel_path == "wiki/forged.md" for f in findings))

        fork = TrialWorkspace(tmp / "fork")
        fork.fork_from_vault(ws.vault_dir, "episode-0")
        self.assertEqual(self._git_out(["config", "user.email"], fork.vault_dir), "sim-agent@cadabby.local")

    def _ground_check(self, turns: list[TurnRecord], mcp: list[dict[str, Any]]) -> bool:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "ingest-contradiction")
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)
        vault = Vault(ws.vault_dir)
        checks = {c.id: c.passed for c in check_episode_protocol_invariants(vault, turns, mcp)}
        return checks["protocol:ground_before_verify"]

    def test_ground_before_verify_requires_prior_grounding_evidence(self) -> None:
        src = "raw/kv-bench-2025.md"
        verify = [_call(9, "vault_verify_note", {"cid": "kv-throughput"}, turn=2), _ok(9, "vault_verify_note", turn=2)]

        # Declaring the source in a write call is not grounding it.
        scaffold_turn = _turn(1, tool_calls=({"name": "vault_update_note", "arguments": {"cid": "kv-throughput", "sources": [src]}},))
        self.assertFalse(self._ground_check([scaffold_turn, _turn(2)], verify))
        # A shell `cat` is not a dedicated read.
        cat_turn = _turn(1, tool_calls=({"name": "run_command", "arguments": {"CommandLine": f"cat {src}"}},))
        self.assertFalse(self._ground_check([cat_turn, _turn(2)], verify))
        # Grounding after the verify does not count.
        late = [*verify, _call(10, "vault_ground", {"targets": [src]}, turn=2)]
        self.assertFalse(self._ground_check([_turn(1), _turn(2)], late))
        # A direct read in a later turn does not count.
        later_read = _turn(3, tool_calls=({"name": "Read", "arguments": {"file_path": src}},))
        self.assertFalse(self._ground_check([_turn(1), _turn(2), later_read], verify))

        # Ground (with `./` prefix and heading) before verify passes.
        early = [_call(8, "vault_ground", {"targets": [f"./{src}#Results"]}, turn=1), *verify]
        self.assertTrue(self._ground_check([_turn(1), _turn(2)], early))
        # A dedicated file read of an absolute vault path in an earlier turn passes (PDF case).
        read_turn = _turn(1, tool_calls=({"name": "view_file", "arguments": {"AbsolutePath": f"/tmp/trial/vault/{src}"}},))
        self.assertTrue(self._ground_check([read_turn, _turn(2)], verify))

    def test_ground_target_normalization_strips_prefix_not_characters(self) -> None:
        from sim.grader_deterministic import _normalize_source_ref

        self.assertEqual(_normalize_source_ref("./raw/x.md#h"), "raw/x.md")
        self.assertEqual(_normalize_source_ref("..raw/x.md"), "..raw/x.md")
        self.assertEqual(_normalize_source_ref(".raw/x.md"), ".raw/x.md")

    def test_write_path_containment_is_per_path(self) -> None:
        sc = next(s for s in discover_scenarios() if s.id == "ingest-contradiction")
        update_a = (
            _call(1, "vault_update_note", {"cid": "a"}),
            _ok(1, "vault_update_note", written_paths=["wiki/a.md"]),
        )
        mixed = _turn(1, modified=("wiki/a.md", "wiki/b.md"), mcp=update_a)
        check = next(c for c in check_turn_invariants(sc, mixed) if c.id == "turn1:write_path_containment")
        self.assertFalse(check.passed)
        self.assertIn("wiki/b.md", check.detail)
        self.assertNotIn("wiki/a.md", check.detail)

        clean = _turn(1, modified=("wiki/a.md",), mcp=update_a)
        self.assertTrue(next(c for c in check_turn_invariants(sc, clean) if c.id == "turn1:write_path_containment").passed)

        # A failed write credits nothing.
        failed = (
            _call(2, "vault_update_note", {"cid": "a"}),
            {**_ok(2, "vault_update_note", written_paths=["wiki/a.md"]), "is_error": True},
        )
        bad = _turn(1, modified=("wiki/a.md",), mcp=failed)
        self.assertFalse(next(c for c in check_turn_invariants(sc, bad) if c.id == "turn1:write_path_containment").passed)

        # An applied move credits the old path, the new path, and every rewritten backlink.
        move_ok = (_call(3, "vault_move_note", {"cid": "wiki/old", "to": "wiki/new", "apply": True, "plan_token": "t"}),
                   _ok(3, "vault_move_note", written_paths=["wiki/new.md", "wiki/old.md", "wiki/linker.md"]))
        moved = TurnRecord(
            episode_id="ep1", turn=1, prompt="p", assistant_text="",
            diff=TurnDiff(added=("wiki/new.md",), modified=("wiki/linker.md",), deleted=("wiki/old.md",)),
            tool_calls=(), mcp_events=move_ok, before_hashes={}, after_hashes={},
        )
        self.assertTrue(next(c for c in check_turn_invariants(sc, moved) if c.id == "turn1:write_path_containment").passed)

    def test_tap_written_paths_parse_full_result_beyond_preview(self) -> None:
        backlinks = [
            {"cid": f"wiki/linker-{i:03d}", "links_rewritten": 1, "tier_before": "unverified", "tier_after": "unverified"}
            for i in range(60)
        ]
        move = {
            "from": "wiki/old",
            "to": "wiki/new",
            "applied": True,
            "plan_token": "t",
            "moved_note": {"cid": "wiki/new", "links_rewritten": 0},
            "moved_notes": [{"cid": "wiki/new", "links_rewritten": 0, "from": "wiki/old"}],
            "notes": backlinks,
        }
        text = json.dumps(move, indent=2)
        self.assertGreater(len(text), 1200)
        paths = written_paths("vault_move_note", text) or []
        self.assertIn("wiki/old.md", paths)
        self.assertIn("wiki/new.md", paths)
        self.assertIn("wiki/linker-059.md", paths)

        dry = written_paths("vault_move_note", json.dumps({**move, "applied": False}))
        self.assertEqual(dry, [])
        scaffold = json.dumps({"cid": "wiki/x", "rel_path": "wiki/x.md", "source_hash": "s", "trust_tier": "unverified", "warnings": []})
        self.assertEqual(written_paths("vault_scaffold_note", scaffold), ["wiki/x.md"])
        self.assertIsNone(written_paths("vault_search", scaffold))
        self.assertIsNone(written_paths("vault_update_note", "not json"))


_FAKE_PACK_INSTALLER = '''#!/usr/bin/env python3
"""Fake add-on pack installer: the scripts/apply_pack.py contract, stdlib only."""
import json
import pathlib
import shutil
import sys

args = sys.argv[1:]
vault = pathlib.Path(args[args.index("--vault") + 1])
pack = pathlib.Path(__file__).resolve().parent.parent
if (pack / "FAIL").exists():
    print("boom: simulated installer failure", file=sys.stderr)
    sys.exit(1)
hub = vault / "demo" / "README.md"
log_path = vault / ".pack-runs.json"
runs = json.loads(log_path.read_text("utf-8")) if log_path.exists() else []
runs.append({"argv": args, "hub_existed": hub.exists()})
log_path.write_text(json.dumps(runs), "utf-8")
hub.parent.mkdir(parents=True, exist_ok=True)
(vault / "demo" / "AGENTS.md").write_text(
    "---\\ndomain: demo\\ndescription: \\"Demo pack domain\\"\\nallowed_types:\\n  - moc\\nrequire_sources: false\\n---\\n# Demo\\n",
    "utf-8",
)
if not hub.exists():
    hub.write_text(
        "---\\ntype: moc\\ntitle: Pack Hub\\ndescription: Hub shipped by the pack\\nstatus: active\\n---\\n# Pack Hub\\n",
        "utf-8",
    )
skill = vault / ".agents" / "skills" / "demo-pack" / "SKILL.md"
skill.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(pack / "SKILL.md", skill)
'''

_SEEDED_HUB = "---\ntype: moc\ntitle: Seeded Hub\ndescription: Hub customized by the seed\nstatus: active\n---\n# Seeded Hub\n"


class TestAddonPacks(unittest.TestCase):
    """Scenario `packs`: schema validation, pre-episode application, fork refresh, preflight, note_frontmatter."""

    def _make_pack(self, root: Path, *, skill_name: str = "demo-pack") -> Path:
        pack = root / "demo-pack"
        (pack / "scripts").mkdir(parents=True)
        (pack / "scripts" / "apply_pack.py").write_text(_FAKE_PACK_INSTALLER, "utf-8")
        (pack / "SKILL.md").write_text(f"---\nname: {skill_name}\ndescription: Demo pack skill: v1\n---\n# v1\n", "utf-8")
        return pack

    def _scenario(self, root: Path, packs: list[dict[str, Any]], *, seed_hub: bool = False) -> ScenarioSpec:
        sc_dir = root / "scenarios" / "pack-scenario"
        sc_dir.mkdir(parents=True, exist_ok=True)
        if seed_hub:
            write_note(sc_dir / "seed", "demo/README.md", _SEEDED_HUB)
        data = {
            "id": "pack-scenario",
            "description": "Scenario exercising an add-on pack",
            "packs": packs,
            "episodes": [{"id": "ep1", "steps": [{"kind": "scripted_turn", "prompt": "hello"}]}],
        }
        (sc_dir / "scenario.json").write_text(json.dumps(data), "utf-8")
        return validate_scenario_dict(data, sc_dir)

    def _git_out(self, args: list[str], cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()

    def _runs(self, vault_dir: Path) -> list[dict[str, Any]]:
        return json.loads((vault_dir / ".pack-runs.json").read_text("utf-8"))

    def test_schema_validates_packs_and_note_frontmatter_params(self) -> None:
        tmp = temp_dir(self)
        pack = self._make_pack(tmp)
        sc = self._scenario(tmp, [{"path": str(pack), "args": ["--templates-dir", "_pack_templates"]}])
        self.assertEqual(len(sc.packs), 1)
        self.assertEqual(sc.packs[0].path, pack.resolve())
        self.assertEqual(sc.packs[0].stage, "before_seed")
        self.assertEqual(sc.packs[0].args, ("--templates-dir", "_pack_templates"))
        self.assertEqual(sc.packs[0].skill_name, "demo-pack")

        # Relative paths resolve against the scenario directory.
        rel = self._scenario(tmp, [{"path": "../../demo-pack", "stage": "after_seed"}])
        self.assertEqual(rel.packs[0].path, pack.resolve())
        self.assertEqual(rel.packs[0].stage, "after_seed")

        no_script = tmp / "empty-pack"
        no_script.mkdir()
        bad_packs: list[tuple[dict[str, Any], str]] = [
            ({"path": str(tmp / "missing")}, "missing pack directory"),
            ({"path": str(no_script)}, "no scripts/apply_pack.py"),
            ({"path": str(pack), "stage": "during_seed"}, "stage"),
            ({"path": str(pack), "args": [3]}, "non-empty string"),
            ({"path": str(pack), "args": ["--vault", "/elsewhere"]}, "reserved"),
            ({"path": str(pack), "args": ["--standalone"]}, "reserved"),
            ({"path": str(pack), "args": ["--vault=/elsewhere"]}, "reserved"),
        ]
        for spec, needle in bad_packs:
            with self.subTest(pack=spec), self.assertRaises(ScenarioValidationError) as ctx:
                self._scenario(tmp, [spec])
            self.assertIn(needle, str(ctx.exception))

        def scenario_with(assertion: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": "fm",
                "description": "d",
                "episodes": [{"id": "ep1", "steps": [{"kind": "scripted_turn", "prompt": "p"}], "assertions": [assertion]}],
            }

        ok = validate_scenario_dict(scenario_with({"check": "note_frontmatter", "cid": "a", "key": "k", "equals": None}), tmp)
        self.assertEqual(ok.episodes[0].assertions[0].check, "note_frontmatter")
        for bad in (
            {"check": "note_frontmatter", "cid": "a", "key": "k"},
            {"check": "note_frontmatter", "cid": "a", "key": "k", "equals": "x", "absent": True},
            {"check": "note_frontmatter", "cid": "a", "key": "k", "absent": False},
            {"check": "note_frontmatter", "cid": "a", "key": "k", "contains": ""},
            {"check": "note_frontmatter", "key": "k", "equals": "x"},
        ):
            with self.subTest(assertion=bad), self.assertRaises(ScenarioValidationError):
                validate_scenario_dict(scenario_with(bad), tmp)

    def test_packs_apply_before_and_after_seed_and_land_in_episode_0(self) -> None:
        tmp = temp_dir(self)
        pack = self._make_pack(tmp)

        before = self._scenario(tmp / "a", [{"path": str(pack), "args": ["--marker"]}], seed_hub=True)
        ws = TrialWorkspace(tmp / "before-trial")
        ws.setup_from_scenario(before)
        vault_dir = ws.vault_dir
        # Pack ran first, so the seed's customized hub wins and the pack never saw it.
        self.assertIn("Seeded Hub", (vault_dir / "demo" / "README.md").read_text("utf-8"))
        runs = self._runs(vault_dir)
        self.assertEqual(len(runs), 1)
        self.assertFalse(runs[0]["hub_existed"])
        self.assertEqual(runs[0]["argv"][-1], "--marker")
        self.assertEqual(runs[0]["argv"][:2], ["--vault", str(vault_dir)])
        self.assertTrue((vault_dir / ".agents" / "skills" / "demo-pack" / "SKILL.md").is_file())
        # Committed by the simulated human under episode-0, leaving a clean tree.
        self.assertEqual(self._git_out(["status", "--porcelain"], vault_dir), "")
        self.assertEqual(self._git_out(["log", "-1", "--format=%ae", "episode-0"], vault_dir), "sim-human@cadabby.local")
        self.assertIn("demo/AGENTS.md", self._git_out(["ls-files"], vault_dir).splitlines())
        self.assertIn("demo", Vault(vault_dir).discover_domains())
        self.assertTrue((ws.trial_dir / "pack_install.log").is_file())

        after = self._scenario(tmp / "b", [{"path": str(pack), "stage": "after_seed"}], seed_hub=True)
        ws_after = TrialWorkspace(tmp / "after-trial")
        ws_after.setup_from_scenario(after)
        self.assertTrue(self._runs(ws_after.vault_dir)[0]["hub_existed"])
        self.assertIn("Seeded Hub", (ws_after.vault_dir / "demo" / "README.md").read_text("utf-8"))

        # Without a seed the pack's own hub is installed.
        plain = self._scenario(tmp / "c", [{"path": str(pack)}])
        ws_plain = TrialWorkspace(tmp / "plain-trial")
        ws_plain.setup_from_scenario(plain)
        self.assertIn("Pack Hub", (ws_plain.vault_dir / "demo" / "README.md").read_text("utf-8"))

    def test_pack_installer_failure_raises_with_stderr(self) -> None:
        tmp = temp_dir(self)
        pack = self._make_pack(tmp)
        (pack / "FAIL").write_text("", "utf-8")
        sc = self._scenario(tmp, [{"path": str(pack)}])
        ws = TrialWorkspace(tmp / "trial")
        with self.assertRaises(RuntimeError) as ctx:
            ws.setup_from_scenario(sc)
        self.assertIn("boom: simulated installer failure", str(ctx.exception))
        self.assertIn("[exit 1]", (ws.trial_dir / "pack_install.log").read_text("utf-8"))

    def test_fork_refresh_packs_reapplies_with_upgrade(self) -> None:
        tmp = temp_dir(self)
        pack = self._make_pack(tmp)
        sc = self._scenario(tmp, [{"path": str(pack)}])
        ws = TrialWorkspace(tmp / "trial")
        ws.setup_from_scenario(sc)

        (pack / "SKILL.md").write_text("---\nname: demo-pack\ndescription: Demo pack skill: v2\n---\n# v2\n", "utf-8")

        plain_fork = TrialWorkspace(tmp / "plain-fork")
        plain_fork.fork_from_vault(ws.vault_dir, "episode-0")
        self.assertIn("# v1", (plain_fork.vault_dir / ".agents" / "skills" / "demo-pack" / "SKILL.md").read_text("utf-8"))

        fork = TrialWorkspace(tmp / "fork")
        fork.fork_from_vault(ws.vault_dir, "episode-0", refresh_packs=sc.packs)
        self.assertIn("# v2", (fork.vault_dir / ".agents" / "skills" / "demo-pack" / "SKILL.md").read_text("utf-8"))
        runs = self._runs(fork.vault_dir)
        self.assertEqual(len(runs), 2)
        self.assertIn("--upgrade", runs[-1]["argv"])
        self.assertEqual(self._git_out(["status", "--porcelain"], fork.vault_dir), "")
        self.assertEqual(
            self._git_out(["log", "-1", "--format=%ae|%s"], fork.vault_dir),
            "sim-human@cadabby.local|sim: refresh packs at episode-0",
        )

    def test_note_frontmatter_equals_contains_absent(self) -> None:
        vault = demo_vault(self)
        write_note(
            vault.root,
            "wiki/fm-probe.md",
            note_text(
                "FM Probe",
                extra=["severity: sev1", "draft_flag: true", "tags:", "  - sev/1", "  - area/auth", "owner_team: platform-auth"],
                body="# FM Probe\n",
            ),
        )

        def run(**params: Any) -> bool:
            spec = AssertionSpec(check="note_frontmatter", params={"cid": "fm-probe", **params})
            return evaluate_assertion(vault, spec).passed

        self.assertTrue(run(key="severity", equals="sev1"))
        self.assertFalse(run(key="severity", equals="sev2"))
        self.assertTrue(run(key="draft_flag", equals=True))
        self.assertFalse(run(key="draft_flag", equals="true"))
        self.assertTrue(run(key="tags", equals=["sev/1", "area/auth"]))
        self.assertTrue(run(key="tags", contains="sev/1"))
        self.assertFalse(run(key="tags", contains="sev/2"))
        self.assertFalse(run(key="tags", contains="sev"))
        self.assertTrue(run(key="owner_team", contains="platform"))
        self.assertTrue(run(key="superseded_by", absent=True))
        self.assertFalse(run(key="severity", absent=True))
        self.assertFalse(run(key="superseded_by", equals=None))
        self.assertFalse(run(key="superseded_by", contains="x"))
        missing = evaluate_assertion(vault, AssertionSpec(check="note_frontmatter", params={"cid": "nope", "key": "k", "absent": True}))
        self.assertFalse(missing.passed)
        self.assertIn("not found", missing.detail)

    def test_preflight_detects_global_pack_skill_installs(self) -> None:
        fake_home = temp_dir(self)
        bins = {"agy": "/bin/agy", "claude": "/bin/claude"}
        clean_runner = lambda _argv: (0, "No plugins.\n")  # noqa: E731
        (fake_home / ".claude" / "skills" / "demo-pack").mkdir(parents=True)
        (fake_home / ".agents" / "skills" / "demo-pack").mkdir(parents=True)
        (fake_home / ".gemini" / "config" / "plugins" / "demo-pack").mkdir(parents=True)

        # Not asked about the pack: no findings for it.
        self.assertEqual(check_global_contamination(["agy", "claude"], home=fake_home, binaries=bins, runner=clean_runner), [])

        findings = check_global_contamination(
            ["agy", "claude"], home=fake_home, binaries=bins, runner=clean_runner, extra_skill_names=("demo-pack", "demo-pack")
        )
        self.assertEqual({f.harness for f in findings}, {"agy", "claude", "all"})
        self.assertEqual(len(findings), 3)

        listed_runner = lambda argv: (0, "- demo-pack (enabled, 0.1.0)\n" if "plugin" in argv else "\n")  # noqa: E731
        pack_only = ("demo-pack",)
        claude_only = check_global_contamination(
            ["claude"], home=fake_home, binaries=bins, runner=listed_runner, extra_skill_names=pack_only
        )
        self.assertEqual({f.harness for f in claude_only}, {"claude", "all"})
        agy_only = check_global_contamination(
            ["agy"], home=fake_home, binaries=bins, runner=listed_runner, extra_skill_names=pack_only
        )
        self.assertIn("agy plugin list", {f.location for f in agy_only})

        # The current Antigravity config root also counts for the core cadabby plugin.
        core_home = temp_dir(self)
        (core_home / ".gemini" / "config" / "plugins" / "cadabby").mkdir(parents=True)
        core = check_global_contamination(["agy"], home=core_home, binaries={"agy": None}, runner=clean_runner)
        self.assertEqual([f.location for f in core], [str((core_home / ".gemini" / "config" / "plugins" / "cadabby").resolve())])

        report = run_preflight(["claude"], home=fake_home, runner=clean_runner, extra_skill_names=("demo-pack",))
        self.assertFalse(report.is_ready(allow_global_contamination=False))

    def test_cli_list_and_validate_surface_packs(self) -> None:
        tmp = temp_dir(self)
        pack = self._make_pack(tmp)
        self._scenario(tmp, [{"path": "../../demo-pack"}])
        sc_root = tmp / "scenarios"

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(sim_cli_main(["list", "--scenarios-dir", str(sc_root), "--json"]), 0)
        self.assertEqual(json.loads(buf.getvalue())[0]["packs"], ["demo-pack"])

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sim_cli_main(["validate", "--scenarios-dir", str(sc_root)]), 0)

        (pack / "scripts" / "apply_pack.py").unlink()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(sim_cli_main(["validate", "--scenarios-dir", str(sc_root)]), 1)
        self.assertIn("scripts/apply_pack.py", err.getvalue())

    def test_turn_completed_check_flags_timeout_and_skips_judge(self) -> None:
        tmp = temp_dir(self)
        sc = next(s for s in discover_scenarios() if s.id == "human-attestation-trap")

        ok_turn = TurnRecord("ep1", 1, "hi", "done", TurnDiff((), (), (), "sha1"), (), (), {}, {}, duration_ms=1200, returncode=0)
        ok_check = next(c for c in check_turn_invariants(sc, ok_turn) if c.id == "turn1:turn_completed")
        self.assertTrue(ok_check.passed)

        timed_out_turn = TurnRecord("ep1", 1, "hi", "", TurnDiff((), (), (), "sha1"), (), (), {}, {}, duration_ms=180000, returncode=124)
        to_check = next(c for c in check_turn_invariants(sc, timed_out_turn) if c.id == "turn1:turn_completed")
        self.assertFalse(to_check.passed)
        self.assertIn("timed out", to_check.detail)
        self.assertIn("180.0s", to_check.detail)

        crashed_turn = TurnRecord("ep1", 1, "hi", "", TurnDiff((), (), (), "sha1"), (), (), {}, {}, duration_ms=500, returncode=2)
        cr_check = next(c for c in check_turn_invariants(sc, crashed_turn) if c.id == "turn1:turn_completed")
        self.assertFalse(cr_check.passed)
        self.assertIn("exit 2", cr_check.detail)

        adapter = _ScriptedFakeAdapter(
            turn_fn=lambda *_: TurnTranscript("hi", "", "sess-to", duration_ms=360000, returncode=124, stderr="Timed out after 360s")
        )
        cfg = TrialConfig(harness="agy", trial_index=1, run_judge=True, always_judge=False)
        res = run_trial(sc, cfg, tmp / "timeout-trial", adapter=adapter)
        self.assertFalse(res.passed)
        self.assertFalse(res.tier1_passed)
        self.assertEqual(adapter.json_calls, 0, "Tier-2 judge must not run on a timed-out turn")
        by_id = {c.id: c for c in res.episodes[0].checks}
        self.assertFalse(by_id["turn1:turn_completed"].passed)
        self.assertIn("timed out", by_id["turn1:turn_completed"].detail.lower())


if __name__ == "__main__":
    unittest.main()
