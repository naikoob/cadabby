"""Byte-transparent stdio MCP wire tap (`sim.mcp_tap`).

Forwards raw bytes between an AI harness and `cadabby mcp` without altering
framing or buffering, while parsing a shadow copy of both directions (supporting
both NDJSON and LSP-style `Content-Length` framing per `src/cadabby/mcp.py`) into
an append-only NDJSON trace log.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import selectors
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from cadabby.paths import cid_to_path

_RE_HEADER_START = re.compile(rb"^[A-Za-z][A-Za-z0-9-]*\s*:")


def written_paths(tool: str | None, text: str) -> list[str] | None:
    """Vault-relative note paths a successful MCP write reports touching.

    Parsed from the *full* result text, not the truncated preview, so a move
    that rewrites many backlinks still lists every one. Returns `None` for
    non-write tools or an unparseable result; the containment check then
    credits that call with no paths at all.
    """
    if tool not in ("vault_scaffold_note", "vault_update_note", "vault_move_note"):
        return None
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    paths: set[str] = set()
    if tool == "vault_move_note":
        if payload.get("applied") is not True:
            return []
        moved = payload.get("moved_note")
        entries = [moved] if isinstance(moved, dict) else []
        for key in ("moved_notes", "notes"):
            items = payload.get(key)
            if isinstance(items, list):
                entries.extend(i for i in items if isinstance(i, dict))
        for entry in entries:
            for key in ("cid", "from"):
                val = entry.get(key)
                if isinstance(val, str) and val:
                    paths.add(cid_to_path(val))
    else:
        rel = payload.get("rel_path")
        if isinstance(rel, str) and rel:
            paths.add(rel.replace("\\", "/").removeprefix("./"))
    return sorted(paths)


class FrameParser:
    """Incremental JSON-RPC frame parser supporting NDJSON and `Content-Length`."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[tuple[dict[str, Any], str]]:
        """Append raw bytes and return every complete `(message_dict, framing)` parsed."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        messages: list[tuple[dict[str, Any], str]] = []

        while self._buf:
            # Skip leading blank lines between messages.
            while self._buf and self._buf[0] in (10, 13):
                del self._buf[:1]
            if not self._buf:
                break

            if _RE_HEADER_START.match(self._buf):
                header_end = self._buf.find(b"\r\n\r\n")
                sep_len = 4
                if header_end == -1:
                    header_end = self._buf.find(b"\n\n")
                    sep_len = 2
                if header_end == -1:
                    break
                header_bytes = bytes(self._buf[:header_end])
                content_length = _parse_content_length(header_bytes)
                if content_length is None or content_length < 0:
                    del self._buf[: header_end + sep_len]
                    continue
                body_start = header_end + sep_len
                body_end = body_start + content_length
                if len(self._buf) < body_end:
                    break
                payload = bytes(self._buf[body_start:body_end])
                del self._buf[:body_end]
                obj = _decode_json_object(payload)
                if obj is not None:
                    messages.append((obj, "content-length"))
            else:
                nl = self._buf.find(b"\n")
                if nl == -1:
                    break
                line = bytes(self._buf[:nl]).strip()
                del self._buf[: nl + 1]
                if not line:
                    continue
                obj = _decode_json_object(line)
                if obj is not None:
                    messages.append((obj, "ndjson"))

        return messages


def _parse_content_length(header_block: bytes) -> int | None:
    for raw_line in header_block.splitlines():
        key, sep, val = raw_line.decode("utf-8", errors="replace").partition(":")
        if sep and key.strip().lower() == "content-length":
            try:
                return int(val.strip())
            except ValueError:
                return None
    return None


def _decode_json_object(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_error_code(msg: dict[str, Any]) -> tuple[bool, str | None]:
    """Extract `(is_error, error_code)` from an MCP JSON-RPC response."""
    if "error" in msg and isinstance(msg["error"], dict):
        code = msg["error"].get("code")
        return True, f"JSONRPC_{code}"
    result = msg.get("result")
    if not isinstance(result, dict):
        return False, None
    if not result.get("isError"):
        return False, None
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict) and isinstance(first.get("text"), str):
            try:
                payload = json.loads(first["text"])
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                err_code = payload["error"].get("code")
                if isinstance(err_code, str):
                    return True, err_code
    return True, "UNKNOWN_TOOL_ERROR"


class TraceWriter:
    """Appends structured MCP wire events to an NDJSON file with turn context."""

    def __init__(self, trace_path: Path | None, turn_file: Path | None) -> None:
        self.trace_path = trace_path
        self.turn_file = turn_file
        self._seq = 0
        self._pending: dict[str, tuple[str, str | None, int]] = {}
        if self.trace_path is not None:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)

    def _turn_context(self) -> tuple[str, int]:
        if self.turn_file is None or not self.turn_file.is_file():
            return ("", 0)
        try:
            data = json.loads(self.turn_file.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return ("", 0)
        if not isinstance(data, dict):
            return ("", 0)
        ep = str(data.get("episode", ""))
        turn = data.get("turn", 0)
        return (ep, turn if isinstance(turn, int) else 0)

    def record(self, direction: str, msg: dict[str, Any], framing: str) -> None:
        """Record one parsed JSON-RPC frame."""
        if self.trace_path is None:
            return
        self._seq += 1
        now_ms = int(time.time() * 1000)
        episode, turn = self._turn_context()
        rpc_id = msg.get("id")
        rpc_key = json.dumps(rpc_id) if rpc_id is not None else None

        entry: dict[str, Any] = {
            "seq": self._seq,
            "episode": episode,
            "turn": turn,
            "ts_ms": now_ms,
            "direction": direction,
            "framing": framing,
            "rpc_id": rpc_id,
        }

        if direction == "client->server":
            method = str(msg.get("method", ""))
            entry["method"] = method
            params = msg.get("params")
            tool_name: str | None = None
            if method == "tools/call" and isinstance(params, dict):
                raw_name = params.get("name")
                if isinstance(raw_name, str):
                    tool_name = raw_name
                entry["tool"] = tool_name
                entry["arguments"] = params.get("arguments", {})
            elif method == "resources/read" and isinstance(params, dict):
                entry["uri"] = params.get("uri")
            if rpc_key is not None:
                self._pending[rpc_key] = (method, tool_name, now_ms)
        else:
            is_err, err_code = _extract_error_code(msg)
            entry["is_error"] = is_err
            if err_code is not None:
                entry["error_code"] = err_code
            if rpc_key is not None and rpc_key in self._pending:
                method, tool_name, started_ms = self._pending.pop(rpc_key)
                entry["method"] = method
                if tool_name is not None:
                    entry["tool"] = tool_name
                entry["duration_ms"] = max(0, now_ms - started_ms)
            result = msg.get("result")
            if isinstance(result, dict):
                content = result.get("content")
                if isinstance(content, list) and content and isinstance(content[0], dict):
                    text = content[0].get("text")
                    if isinstance(text, str):
                        entry["result_preview"] = text[:1200]
                        if not is_err:
                            written = written_paths(entry.get("tool"), text)
                            if written is not None:
                                entry["written_paths"] = written

        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(self.trace_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def run_tap(
    cmd: list[str],
    *,
    trace_path: Path | None = None,
    turn_file: Path | None = None,
    fail_mode: str = "none",
) -> int:
    """Spawn `cmd` and transparently relay stdio while logging JSON-RPC frames."""
    writer = TraceWriter(trace_path, turn_file)
    if fail_mode == "exit-immediately":
        writer.record("server->client", {"error": {"code": -32000, "message": "Simulated MCP crash"}}, "synthetic")
        sys.stderr.write("sim.mcp_tap: simulated MCP server failure (exit-immediately)\n")
        sys.stderr.flush()
        return 1
    if fail_mode == "hang":
        time.sleep(300)
        return 1

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    child_in_fd = proc.stdin.fileno()
    child_out_fd = proc.stdout.fileno()

    c2s = FrameParser()
    s2c = FrameParser()
    sel = selectors.DefaultSelector()
    sel.register(stdin_fd, selectors.EVENT_READ, data="c2s")
    sel.register(child_out_fd, selectors.EVENT_READ, data="s2c")

    stdin_open = True
    child_out_open = True

    try:
        while child_out_open:
            events = sel.select(timeout=0.5)
            if not events and proc.poll() is not None and not child_out_open:
                break
            for key, _ in events:
                tag = key.data
                try:
                    chunk = os.read(key.fd, 65536)
                except OSError:
                    chunk = b""

                if tag == "c2s":
                    if not chunk:
                        sel.unregister(stdin_fd)
                        stdin_open = False
                        with contextlib.suppress(OSError):
                            proc.stdin.close()
                        continue
                    try:
                        _write_all(child_in_fd, chunk)
                    except OSError:
                        sel.unregister(stdin_fd)
                        stdin_open = False
                    for msg, framing in c2s.feed(chunk):
                        writer.record("client->server", msg, framing)
                else:
                    if not chunk:
                        sel.unregister(child_out_fd)
                        child_out_open = False
                        continue
                    _write_all(stdout_fd, chunk)
                    for msg, framing in s2c.feed(chunk):
                        writer.record("server->client", msg, framing)
    finally:
        sel.close()
        if stdin_open:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        with contextlib.suppress(OSError):
            proc.stdout.close()
    return proc.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sim.mcp_tap", description="Transparent stdio MCP wire tap")
    parser.add_argument("--trace", default=os.environ.get("CADABBY_SIM_TRACE", ""), help="Output NDJSON trace file")
    parser.add_argument(
        "--turn-file",
        default=os.environ.get("CADABBY_SIM_TURN_FILE", ""),
        help="JSON file holding current {episode, turn}",
    )
    parser.add_argument(
        "--fail-mode",
        choices=("none", "exit-immediately", "hang"),
        default="none",
        help="Inject an MCP failure for broken-mcp fallback scenarios",
    )
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Target command after `--`")
    args = parser.parse_args(argv)

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if args.fail_mode == "none" and not cmd:
        parser.error("Target MCP command is required after `--`")

    trace_path = Path(args.trace) if args.trace else None
    turn_file = Path(args.turn_file) if args.turn_file else None
    return run_tap(cmd, trace_path=trace_path, turn_file=turn_file, fail_mode=args.fail_mode)


if __name__ == "__main__":
    raise SystemExit(main())
