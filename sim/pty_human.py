"""Real PTY driver for `cadabby verify <cid> --human` (§3.5).

Matches `_confirm_human_attestation` in `src/cadabby/cli.py`: spawns
`cadabby verify --human` on a pseudo-terminal, waits for the 4-hex-char
confirmation token prompt, echoes the token back, and returns the result.
"""

from __future__ import annotations

import getpass
import os
import pty
import re
import selectors
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from cadabby.okf import actor_name

_RE_TOKEN_PROMPT = re.compile(r"Type ([0-9a-f]{4}) to sign, anything else to abort:\s*")
_RE_BODY_HASH = re.compile(r"^\s*body:\s*(sha256:[0-9a-f]+)\s*$", re.M)


@dataclass(frozen=True)
class HumanVerifyResult:
    """Outcome of a simulated human `cadabby verify --human` execution."""

    cid: str
    actor: str
    body_hash: str | None
    output: str
    returncode: int


def default_human_actor() -> str:
    """Return the `human:<name>` actor string `cadabby verify --human` stamps for the current OS user."""
    name = actor_name(getpass.getuser())
    if not name:
        raise RuntimeError("Current OS username does not map to a valid Cadabby actor name")
    return f"human:{name}"


def run_human_verify(
    vault_root: Path,
    cid: str,
    *,
    method: str | None = None,
    repo_root: Path | None = None,
    timeout_s: float = 15.0,
) -> HumanVerifyResult:
    """Execute `cadabby verify <cid> --human` inside a real PTY and confirm the one-time token."""
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    argv = [
        sys.executable,
        "-m",
        "cadabby",
        "--vault",
        str(vault_root.resolve()),
        "verify",
        cid,
        "--human",
    ]
    if method:
        argv += ["--method", method]

    env = dict(os.environ)
    env.pop("CADABBY_VAULT", None)
    src_path = str(root / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path

    master_fd, slave_fd = pty.openpty()
    proc: subprocess.Popen[bytes] | None = None
    buf = bytearray()
    token_sent = False
    deadline = time.monotonic() + timeout_s

    try:
        proc = subprocess.Popen(
            argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=str(vault_root.resolve()),
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        sel = selectors.DefaultSelector()
        sel.register(master_fd, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    raise TimeoutError(
                        f"cadabby verify --human timed out after {timeout_s}s; output:\n{buf.decode('utf-8', errors='replace')}"
                    )
                events = sel.select(timeout=min(0.25, remaining))
                if not events:
                    if proc.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    # On Linux, reading the PTY master raises EIO once the slave closes.
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if not token_sent:
                    text_so_far = buf.decode("utf-8", errors="replace")
                    match = _RE_TOKEN_PROMPT.search(text_so_far)
                    if match:
                        token = match.group(1)
                        os.write(master_fd, (token + "\n").encode("utf-8"))
                        token_sent = True
        finally:
            sel.close()

        returncode = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()

    output = buf.decode("utf-8", errors="replace")
    hash_match = _RE_BODY_HASH.search(output)
    body_hash = hash_match.group(1) if hash_match else None
    if returncode != 0:
        raise RuntimeError(f"cadabby verify {cid!r} --human failed (exit {returncode}):\n{output}")

    return HumanVerifyResult(
        cid=cid,
        actor=default_human_actor(),
        body_hash=body_hash,
        output=output,
        returncode=returncode,
    )
