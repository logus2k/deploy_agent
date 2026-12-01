"""Read-only client for the codebase-memory graph.

Talks MCP over a PERSISTENT stdio session rather than spawning the binary per
query. Measured on this host: the binary is a ~280 MB static executable and
costs ~1.0 s to start, while an actual query takes ~12 ms — so one-shot
invocation made a six-query check pay six seconds of process startup for well
under a second of work. One handshake, then every call is sub-20 ms.

If the session cannot be established the client falls back to the one-shot CLI,
so a check degrades in speed rather than failing outright.

Everything here is READ-ONLY except ``index``. A check must never mutate the
graph as a side effect of asking it a question.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading

DEFAULT_BINARY = os.environ.get("CODEBASE_MEMORY_BINARY", "codebase-memory-mcp")
#: indexing a whole repo is the only slow call; queries are milliseconds
INDEX_TIMEOUT = 900
QUERY_TIMEOUT = 120
HANDSHAKE_TIMEOUT = 60

_PROTOCOL_VERSION = "2024-11-05"


class GraphUnavailable(RuntimeError):
    """The graph could not be reached or the project is not indexed.

    Raised rather than swallowed: a check that needs the graph and cannot get it
    must be reported as SKIPPED, never as passing.
    """


class _Session:
    """One long-lived MCP stdio session. Serialised by a lock — the JSON-RPC ids
    must not interleave across threads."""

    def __init__(self, binary: str) -> None:
        self.binary = binary
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    # ------------------------------------------------------------- lifecycle --

    def _spawn(self) -> subprocess.Popen:
        try:
            proc = subprocess.Popen(
                [self.binary],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
                # Own process group: the server spawns a helper of its own, so
                # signalling only the parent orphans the child. close() signals
                # the whole group.
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            raise GraphUnavailable(f"cannot start {self.binary}: {exc}") from exc

        self._proc = proc
        self._next_id = 0
        try:
            self._request("initialize", {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "deploy-agent-precheck", "version": "1"},
            }, timeout=HANDSHAKE_TIMEOUT)
            self._notify("notifications/initialized", {})
        except GraphUnavailable:
            self.close()
            raise
        return proc

    def _live(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            return self._spawn()
        return self._proc

    def close(self) -> None:
        """Shut the session down and REAP it. Closing stdin is not enough — the
        server may keep running, and a kill() without a following wait() leaves a
        zombie, so a long-running service accumulates one dead ~280 MB process per
        run. Escalate EOF -> terminate -> kill, waiting after each."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None

        def _signal_group(sig) -> None:
            if pgid is None:
                return
            try:
                os.killpg(pgid, sig)
            except OSError:
                pass

        for sig in (None, signal.SIGTERM, signal.SIGKILL):
            if sig is not None:
                _signal_group(sig)
            try:
                proc.wait(timeout=3)
                break
            except subprocess.TimeoutExpired:
                continue
        # The helper the server spawned shares the group; make sure it is gone too.
        _signal_group(signal.SIGKILL)

    # ----------------------------------------------------------------- rpc --

    def _notify(self, method: str, params: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def _request(self, method: str, params: dict, timeout: int) -> dict:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise GraphUnavailable("session is not running")

        self._next_id += 1
        req_id = self._next_id
        try:
            proc.stdin.write(json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise GraphUnavailable(f"{method}: write failed ({exc})") from exc

        # The server also emits plain log lines on stdout; skip anything that is
        # not the JSON-RPC reply to THIS id.
        deadline = threading.Event()
        timer = threading.Timer(timeout, deadline.set)
        timer.start()
        try:
            while not deadline.is_set():
                line = proc.stdout.readline()
                if not line:
                    raise GraphUnavailable(f"{method}: server closed the stream")
                line = line.strip()
                if not line or line[0] != "{":
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    raise GraphUnavailable(f"{method}: {str(msg['error'])[:300]}")
                return msg.get("result") or {}
            raise GraphUnavailable(f"{method}: timed out after {timeout}s")
        finally:
            timer.cancel()

    def call_tool(self, tool: str, args: dict, timeout: int) -> dict:
        with self._lock:
            self._live()
            return self._request("tools/call", {"name": tool, "arguments": args}, timeout)


class CodeGraph:
    def __init__(self, project: str, binary: str | None = None) -> None:
        self.project = project
        binary = binary or os.environ.get("CODEBASE_MEMORY_BINARY") or DEFAULT_BINARY
        self.binary = shutil.which(binary) or binary
        self._session = _Session(self.binary)
        self._session_failed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    # ---------------------------------------------------------------- call --

    def _call(self, tool: str, args: dict, timeout: int = QUERY_TIMEOUT) -> dict:
        if not self._session_failed:
            try:
                return self._session.call_tool(tool, args, timeout)
            except GraphUnavailable:
                # One retry: a session can die between calls (idle timeout, crash).
                try:
                    self._session.close()
                    return self._session.call_tool(tool, args, timeout)
                except GraphUnavailable:
                    self._session_failed = True   # fall back for the rest of this run
        return self._call_oneshot(tool, args, timeout)

    def _call_oneshot(self, tool: str, args: dict, timeout: int) -> dict:
        """Fallback: `cli --json <tool> <args>`. Correct but ~1 s of process
        startup per call, so it is the degraded path, never the default."""
        cmd = [self.binary, "cli", "--json", tool, json.dumps(args)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError as exc:
            raise GraphUnavailable(f"cannot execute {self.binary}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise GraphUnavailable(f"{tool} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise GraphUnavailable(
                f"{tool} exited {proc.returncode}: {(proc.stderr or '').strip()[:400]}")
        envelope = self._envelope(proc.stdout)
        if envelope.get("isError"):
            raise GraphUnavailable(f"{tool}: {self._text(envelope)[:400]}")
        return envelope

    @staticmethod
    def _envelope(stdout: str) -> dict:
        """The binary logs to stdout before the payload; the envelope is the last
        line that parses as a JSON object."""
        for line in reversed([ln for ln in stdout.splitlines() if ln.strip()]):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        raise GraphUnavailable("no JSON envelope on stdout")

    @staticmethod
    def _text(envelope: dict) -> str:
        for block in envelope.get("content") or []:
            if block.get("type") == "text":
                return block.get("text") or ""
        return ""

    def _structured(self, envelope: dict) -> dict:
        """Prefer structuredContent; fall back to a text block that is itself JSON."""
        if isinstance(envelope.get("structuredContent"), dict):
            return envelope["structuredContent"]
        text = self._text(envelope).strip()
        if text.startswith("{"):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass
        raise GraphUnavailable("response carried no structured payload")

    # -------------------------------------------------------------- public --

    def is_indexed(self) -> bool:
        try:
            env = self._call("index_status", {"project": self.project})
        except GraphUnavailable:
            return False
        payload = self._text(env)
        if payload.strip().startswith("{"):
            try:
                return json.loads(payload).get("status") == "ready"
            except json.JSONDecodeError:
                return False
        return "ready" in payload

    def index(self, repo_path: str, mode: str = "moderate") -> dict:
        """Index (or re-index) the repo. The only non-read-only call here."""
        env = self._call("index_repository",
                         {"repo_path": repo_path, "name": self.project, "mode": mode},
                         timeout=INDEX_TIMEOUT)
        return self._structured(env)

    def rows(self, label: str, limit: int = 200) -> list[dict]:
        """Every node of one label, keyed by the response's own columns.

        Pages until has_more clears — a silently truncated sweep would make an
        exhaustive check quietly non-exhaustive.
        """
        out: list[dict] = []
        offset = 0
        while True:
            env = self._call("search_graph", {
                "project": self.project, "label": label,
                "limit": limit, "offset": offset, "format": "json",
            })
            payload = self._structured(env)
            cols = payload.get("cols") or []
            for group in payload.get("groups") or []:
                prefix = group.get("qn_prefix") or ""
                for row in group.get("rows") or []:
                    record = dict(zip(cols, row))
                    name = str(record.get("name", ""))
                    record["qn"] = f"{prefix}.{name}" if prefix else name
                    record["file"] = group.get("file") or ""
                    out.append(record)
            if not payload.get("has_more"):
                break
            offset += limit
        return out

    def callables(self) -> list[dict]:
        """Functions and methods, with their selected in/out degree."""
        return self.rows("Function") + self.rows("Method")

    def routes(self) -> list[str]:
        return [str(r.get("name", "")) for r in self.rows("Route")]
