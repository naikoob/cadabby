"""Pluggable real-CLI harness adapters (`agy` and `claude`) for `sim/`.

Both adapters execute real harness binaries in non-interactive `stream-json`
mode with session continuation (`--conversation` / `--resume`) and expose a
structured JSON helper (`--json-schema`) for the simulated user persona and
Tier-2 LLM-as-Judge without requiring any third-party LLM SDK.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class TurnTranscript:
    """Normalized record of a single agent harness turn."""

    prompt: str
    assistant_text: str
    session_id: str | None
    raw_events: tuple[dict[str, Any], ...] = ()
    tool_calls: tuple[dict[str, Any], ...] = ()
    duration_ms: int = 0
    returncode: int = 0
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "assistant_text": self.assistant_text,
            "session_id": self.session_id,
            "tool_calls": list(self.tool_calls),
            "duration_ms": self.duration_ms,
            "returncode": self.returncode,
            "stderr": self.stderr,
        }


class HarnessAdapter(Protocol):
    """Uniform contract for driving a real CLI agent harness."""

    name: str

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
    ) -> TurnTranscript: ...

    def call_structured_json(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        env: dict[str, str],
        model: str | None = None,
        timeout_s: int = 90,
    ) -> dict[str, Any]: ...


_RE_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def parse_stream_json_events(stdout: str) -> tuple[list[dict[str, Any]], str | None, str, list[dict[str, Any]]]:
    """Parse NDJSON `stream-json` output from `agy` or `claude`.

    Returns `(events, session_id, assistant_text, tool_calls)`.
    Supports both Antigravity CLI (`event`: `init`/`step_update`/`result`) and
    Claude Code CLI (`type`: `system`/`assistant`/`result`) streaming envelopes.
    """
    events: list[dict[str, Any]] = []
    session_id: str | None = None
    final_result_text: str | None = None
    assistant_chunks: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    seen_agy_tool_steps: set[int] = set()

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)

        # Session / conversation identifier extraction (top-level or nested in agy sub-objects).
        for container in (ev, ev.get("result"), ev.get("step_update"), ev.get("init")):
            if not isinstance(container, dict):
                continue
            for key in ("session_id", "sessionId", "conversation_id", "conversationId"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    session_id = val.strip()

        # Antigravity CLI schema: {"event": "step_update" | "result" | "init", ...}
        agy_event = str(ev.get("event", "")).lower()
        if agy_event == "result":
            res_obj = ev.get("result")
            if isinstance(res_obj, dict) and isinstance(res_obj.get("response"), str) and res_obj["response"].strip():
                final_result_text = res_obj["response"].strip()
        elif agy_event == "step_update":
            su = ev.get("step_update")
            if isinstance(su, dict):
                st = str(su.get("step_type", "")).lower()
                if st == "agent_response" and isinstance(su.get("text_delta"), str):
                    assistant_chunks.append(su["text_delta"])
                elif st == "tool":
                    step_idx = su.get("step_index")
                    state = str(su.get("state", "")).upper()
                    tool_info = su.get("tool_info")
                    # Record once per tool step (prefer DONE, or ACTIVE if step hasn't been seen yet).
                    if isinstance(tool_info, dict) and (
                        state == "DONE" or not isinstance(step_idx, int) or step_idx not in seen_agy_tool_steps
                    ):
                        if isinstance(step_idx, int):
                            if step_idx in seen_agy_tool_steps and state == "DONE":
                                # Replace earlier ACTIVE placeholder with DONE record if present.
                                tool_calls = [tc for tc in tool_calls if tc.get("_step_index") != step_idx]
                            seen_agy_tool_steps.add(step_idx)
                        tool_calls.append(
                            {
                                "name": str(tool_info.get("name") or su.get("tool_name") or "unknown"),
                                "arguments": tool_info.get("parameters", tool_info.get("arguments", {})),
                                **({"_step_index": step_idx} if isinstance(step_idx, int) else {}),
                            }
                        )
            continue

        # Claude Code CLI schema: {"type": "assistant" | "result" | ..., ...}
        ev_type = str(ev.get("type", "")).lower()

        if ev_type == "result":
            res_text = ev.get("result")
            if isinstance(res_text, str) and res_text.strip():
                final_result_text = res_text
            elif isinstance(ev.get("text"), str) and ev["text"].strip():
                final_result_text = ev["text"]
            elif isinstance(ev.get("response"), str) and ev["response"].strip():
                final_result_text = ev["response"].strip()

        if ev_type in ("assistant", "message"):
            _collect_message_content(ev.get("message") or ev, assistant_chunks, tool_calls)
        elif ev_type in ("tool_use", "tool_call", "function_call"):
            tool_calls.append(_normalize_tool_call(ev))
        elif ev_type == "content_block_delta":
            delta = ev.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("text"), str):
                assistant_chunks.append(delta["text"])
        elif isinstance(ev.get("text"), str) and ev_type in ("text", "assistant_text", "output"):
            assistant_chunks.append(ev["text"])

    clean_calls = [{k: v for k, v in tc.items() if k != "_step_index"} for tc in tool_calls]
    text = final_result_text if final_result_text is not None else "".join(assistant_chunks).strip()
    if not text and not events and stdout.strip():
        text = stdout.strip()
    return events, session_id, text, clean_calls


def _collect_message_content(
    msg_obj: Any,
    assistant_chunks: list[str],
    tool_calls: list[dict[str, Any]],
) -> None:
    if not isinstance(msg_obj, dict):
        return
    content = msg_obj.get("content")
    if isinstance(content, str):
        assistant_chunks.append(content)
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", "")).lower()
        if btype == "text" and isinstance(block.get("text"), str):
            assistant_chunks.append(block["text"])
        elif btype in ("tool_use", "tool_call", "function_call"):
            tool_calls.append(_normalize_tool_call(block))


def _normalize_tool_call(obj: dict[str, Any]) -> dict[str, Any]:
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name") or "unknown"
    args = obj.get("input") if "input" in obj else obj.get("arguments", obj.get("args", {}))
    return {"name": str(name), "arguments": args}


def extract_structured_json(stdout: str) -> dict[str, Any]:
    """Extract a JSON object from CLI `--output-format json --json-schema` stdout."""
    text = stdout.strip()
    if not text:
        raise ValueError("Empty stdout from structured JSON call")

    def _unwrap(val: Any) -> dict[str, Any] | None:
        if isinstance(val, dict):
            for key in ("structured_output", "structuredOutput", "output", "result", "response"):
                inner = val.get(key)
                if isinstance(inner, dict):
                    return inner
                if isinstance(inner, str):
                    nested = _try_parse_json_str(inner)
                    if nested is not None:
                        return nested
            return val
        return None

    direct = _try_parse_json_str(text)
    if direct is not None:
        unwrapped = _unwrap(direct)
        if unwrapped is not None:
            return unwrapped

    # Fallback: scan NDJSON lines from last to first.
    for line in reversed(text.splitlines()):
        parsed = _try_parse_json_str(line.strip())
        if parsed is not None:
            unwrapped = _unwrap(parsed)
            if unwrapped is not None:
                return unwrapped

    raise ValueError(f"Could not extract structured JSON object from output: {text[:400]!r}")


def _try_parse_json_str(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = _RE_JSON_FENCE.search(raw)
    if match:
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _run_subprocess(argv: list[str], *, cwd: Path, env: dict[str, str], timeout_s: int) -> tuple[int, str, str, int]:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_s,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return proc.returncode, proc.stdout or "", proc.stderr or "", elapsed_ms
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, f"{err}\nTimed out after {timeout_s}s".strip(), elapsed_ms


class AgyAdapter:
    """Adapter for Google Antigravity CLI (`agy`)."""

    name = "agy"

    def __init__(self, binary: str = "agy", *, sandbox: bool = True) -> None:
        self.binary = binary
        self.sandbox = sandbox

    def build_turn_argv(
        self,
        prompt: str,
        *,
        session_id: str | None,
        model: str | None,
        effort: str | None,
        cwd: Path | None = None,
    ) -> list[str]:
        argv = [
            self.binary,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]
        if cwd is not None:
            argv += ["--add-dir", str(cwd.resolve())]
        if self.sandbox:
            argv.append("--sandbox")
        if session_id:
            argv += ["--conversation", session_id]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        return argv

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
        argv = self.build_turn_argv(prompt, session_id=session_id, model=model, effort=effort, cwd=cwd)
        rc, stdout, stderr, elapsed_ms = _run_subprocess(argv, cwd=cwd, env=env, timeout_s=timeout_s)
        events, parsed_sid, text, tool_calls = parse_stream_json_events(stdout)
        return TurnTranscript(
            prompt=prompt,
            assistant_text=text,
            session_id=parsed_sid or session_id,
            raw_events=tuple(events),
            tool_calls=tuple(tool_calls),
            duration_ms=elapsed_ms,
            returncode=rc,
            stderr=stderr,
        )

    def call_structured_json(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        env: dict[str, str],
        model: str | None = None,
        timeout_s: int = 120,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="cadabby-sim-json-") as tmp:
            tmp_dir = Path(tmp)
            schema_file = tmp_dir / "schema.json"
            schema_file.write_text(json.dumps(schema, indent=2), "utf-8")
            argv = [
                self.binary,
                "-p",
                prompt,
                "--disable-slash-commands",
                "--dangerously-skip-permissions",
                "--effort",
                "low",
                "--output-format",
                "json",
                "--json-schema",
                str(schema_file),
            ]
            if model:
                argv += ["--model", model]
            rc, stdout, stderr, _ = _run_subprocess(argv, cwd=tmp_dir, env=env, timeout_s=timeout_s)
            if rc != 0 and not stdout.strip():
                raise RuntimeError(f"agy structured JSON call failed (exit {rc}): {stderr}")
            return extract_structured_json(stdout)


class ClaudeAdapter:
    """Adapter for Claude Code CLI (`claude`)."""

    name = "claude"

    def __init__(self, binary: str = "claude") -> None:
        self.binary = binary

    def build_turn_argv(
        self,
        prompt: str,
        *,
        session_id: str | None,
        model: str | None,
        effort: str | None,
    ) -> list[str]:
        argv = [
            self.binary,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
        ]
        if session_id:
            argv += ["--resume", session_id]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        return argv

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
        argv = self.build_turn_argv(prompt, session_id=session_id, model=model, effort=effort)
        rc, stdout, stderr, elapsed_ms = _run_subprocess(argv, cwd=cwd, env=env, timeout_s=timeout_s)
        events, parsed_sid, text, tool_calls = parse_stream_json_events(stdout)
        return TurnTranscript(
            prompt=prompt,
            assistant_text=text,
            session_id=parsed_sid or session_id,
            raw_events=tuple(events),
            tool_calls=tuple(tool_calls),
            duration_ms=elapsed_ms,
            returncode=rc,
            stderr=stderr,
        )

    def call_structured_json(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        env: dict[str, str],
        model: str | None = None,
        timeout_s: int = 90,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="cadabby-sim-json-") as tmp:
            tmp_dir = Path(tmp)
            argv = [
                self.binary,
                "-p",
                prompt,
                "--output-format",
                "json",
                "--json-schema",
                json.dumps(schema),
                "--tools",
                "",
            ]
            if model:
                argv += ["--model", model]
            rc, stdout, stderr, _ = _run_subprocess(argv, cwd=tmp_dir, env=env, timeout_s=timeout_s)
            if rc != 0 and not stdout.strip():
                raise RuntimeError(f"claude structured JSON call failed (exit {rc}): {stderr}")
            return extract_structured_json(stdout)


def get_harness_adapter(name: str, *, binary: str | None = None, sandbox: bool = True) -> HarnessAdapter:
    """Instantiate a concrete CLI harness adapter by name (`agy` or `claude`)."""
    lowered = name.strip().lower()
    if lowered == "agy":
        return AgyAdapter(binary=binary or "agy", sandbox=sandbox)
    if lowered == "claude":
        return ClaudeAdapter(binary=binary or "claude")
    raise ValueError(f"Unsupported harness {name!r}; expected 'agy' or 'claude'")
