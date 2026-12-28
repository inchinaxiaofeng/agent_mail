"""Local Desktop queue shared by the internal listener and team mailboxes."""

import io
import json
import logging
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


_RPC_TIMEOUT = 15


class Busy(Exception):
    """The queue has not been touched. A later attempt is safe."""


def _final_text(turn):
    """Only a terminal, visible answer to one request may leave this thread."""
    items = turn["items"]
    if turn.get("error") or turn.get("itemsView", "full") != "full":
        return None
    # A human may steer a running turn. Its final answer could then refer to
    # something other than the queued prompt, even if the receipt matched.
    users = [i for i in items if i["type"] == "userMessage"]
    if len(users) != 1 or len(users[0]["content"]) != 1:
        return None
    # Older providers have no phase. Only accept the terminal item, never
    # search backwards through tools, partial replies or hidden answers.
    item = items[-1]
    if (
        item["type"] != "agentMessage"
        or item.get("phase") not in ("final_answer", None)
        or item.get("delivery") is not None
        or item.get("questions")
    ):
        return None
    moderation = item.get("moderation")
    if moderation is not None:
        if not isinstance(moderation, dict) or moderation.get("moderated") is not False:
            return None
        display = moderation.get("display")
        if display is not None and (not isinstance(display, dict) or display.get("mode") != "show"):
            return None
    text = item.get("text")
    return text if isinstance(text, str) and text.strip() else None


def matches_thread(thread, sid, project):
    path = Path(thread.get("path") or "")
    if (
        thread["id"] != sid
        or thread.get("canAcceptDirectInput") is False
        or "archived_sessions" in {os.path.normcase(p) for p in path.parts}
    ):
        return False
    cwd = Path(thread["cwd"])
    if not os.path.isabs(project):
        return cwd.name == project
    # Native Windows may report a verbatim path for the same workspace.
    if os.name == "nt":
        return cwd.samefile(project)
    return cwd.resolve() == Path(project).resolve()


class Server:
    """Use a short-lived private app-server so the next wake reads fresh history."""

    def __init__(self, cli, url, ws):
        self.cli, self.url, self.ws = cli, url, ws
        self.seq = 0
        self.rpc(
            "initialize",
            clientInfo={"name": "agent_mail", "version": "1.0"},
            capabilities={"experimentalApi": True},
        )
        self.ws.send('{"method":"initialized"}')

    def rpc(self, method, **params):
        self.seq += 1
        self.ws.send(json.dumps(dict(id=self.seq, method=method, params=params)))
        deadline = time.monotonic() + _RPC_TIMEOUT
        while time.monotonic() < deadline:
            if self.url is None:
                raw = self.ws.recv(timeout=max(0, deadline - time.monotonic()))
            else:
                raw = self.ws.recv()
            obj = json.loads(raw)
            if "method" in obj:
                if "id" in obj:
                    # Never grant unattended approval or interactive input.
                    self.ws.send(
                        json.dumps(
                            {
                                "id": obj["id"],
                                "error": {
                                    "code": -32601,
                                    "message": "No unattended input",
                                },
                            }
                        )
                    )
                continue
            if obj.get("id") == self.seq:
                if "error" in obj:
                    raise RuntimeError(method)
                return obj["result"]
        raise TimeoutError(method)

    def last(self, sid, view="notLoaded"):
        turns = self.rpc("thread/turns/list", threadId=sid, limit=1, itemsView=view)[
            "data"
        ]
        return turns[0] if turns else {}

    def check(self, sid, project):
        thread = self.rpc("thread/read", threadId=sid, includeTurns=False)["thread"]
        if not matches_thread(thread, sid, project):
            raise ValueError("Target no longer matches")
        last = self.last(sid)
        # A separate app-server can label an ongoing Desktop turn as interrupted.
        if (
            thread["status"]["type"] == "active"
            or not last.get("completedAt")
            or self.rpc("thread/queue/list", threadId=sid, limit=1)["data"]
        ):
            raise Busy()
        return last["id"]

    def send(self, sid, previous, text):
        self.last_answer = None
        if self.url is None:
            # Same queue as codex queue --resume. Never retry an ambiguous enqueue
            # or substitute turn/start, which could interrupt another user's turn.
            cid = str(uuid.uuid4())
            queued = self.rpc(
                "thread/queue/add", threadId=sid, clientUserMessageId=cid,
                input=[{"type": "text", "text": text}],
            )["queuedSubmission"]
            if not queued.get("id") or queued.get("clientUserMessageId") != cid:
                raise RuntimeError("Unconfirmed queue receipt")
            resumed = self.rpc("thread/resume", threadId=sid, excludeTurns=True)
            if resumed["thread"]["id"] != sid:
                raise RuntimeError("Unexpected resumed thread")
        else:
            cid = None
            self._queue_remote(sid, text)
        return self._wait(sid, previous, text, cid)

    def _queue_remote(self, sid, text):
        result = subprocess.run(
            [
                self.cli,
                "queue",
                "--remote",
                self.url,
                "--thread",
                sid,
                "--resume",
                "--message",
                text,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        # A resume failure can still return exit code zero.
        receipt = re.fullmatch(
            r"Queued message [0-9a-f-]+ for thread " + re.escape(sid) + r"\.",
            result.stdout.strip(),
        )
        uncertain = result.returncode or not receipt or result.stderr.strip()
        if uncertain:
            logging.warning(
                "Queue response inconclusive. Checking the turn without resending."
            )

    def _wait(self, sid, previous, text, cid):
        start = time.monotonic()
        deadline = start + 300
        while time.monotonic() < deadline:
            time.sleep(1)
            last = self.last(sid)
            if last.get("id") == previous:
                if time.monotonic() - start > 45:
                    raise TimeoutError("No new turn")
                continue
            if last.get("status") == "inProgress" or not last.get("completedAt"):
                continue
            row = self.last(sid, "full")
            matches = any(
                part.get("text") == text
                for item in row.get("items", [])
                if item["type"] == "userMessage" and (cid is None or item.get("clientId") == cid)
                for part in item.get("content", [])
            )
            if (
                row.get("status") == "completed"
                and row.get("completedAt")
                and row.get("id")
                and row["id"] == last.get("id")
                and matches
            ):
                answer = _final_text(row)
                if answer:
                    self.last_answer = (sid, row["id"], answer)
                return row["id"]
            raise RuntimeError("No matching completed turn")
        raise TimeoutError("Turn completion")


class _Stdio:
    """A private JSONL channel. Windows select() cannot wait on anonymous pipes."""

    def __init__(self, proc):
        self._incoming = queue.SimpleQueue()
        self._outgoing = queue.SimpleQueue()
        self._proc = proc
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._reader.start()
        self._writer.start()

    def _read(self):
        try:
            with io.BufferedReader(self._proc.stdout) as stream:
                for line in stream:
                    self._incoming.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._incoming.put(None)

    def _write(self):
        # Keep RPC timeouts effective even if a child stops reading a full pipe.
        try:
            with self._proc.stdin as stream:
                for line in iter(self._outgoing.get, None):
                    while line:
                        size = stream.write(line)
                        if not size:
                            raise BrokenPipeError()
                        line = line[size:]
        except (OSError, ValueError):
            self._incoming.put(None)

    def send(self, payload):
        self._outgoing.put(payload.encode("utf-8") + b"\n")

    def recv(self, timeout):
        try:
            line = self._incoming.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("Codex app-server response") from None
        if line is None:
            raise RuntimeError("Codex app-server pipe closed")
        return line

    def close(self):
        self._outgoing.put(None)
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=5)
        self._writer.join(timeout=1)
        self._reader.join(timeout=1)


@contextmanager
def stdio_server(cli):
    """Own one private app-server. Only constant arguments reach a Windows npm shim."""
    exe = shutil.which(os.fspath(cli))
    if not exe:
        raise FileNotFoundError("Codex CLI unavailable")
    proc = subprocess.Popen(
        [exe, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with closing(_Stdio(proc)) as channel:
        yield Server(exe, None, channel)


@contextmanager
def private_server(cli):
    if os.name == "nt":
        with stdio_server(cli) as server:
            yield server
        return

    import websocket

    with tempfile.TemporaryDirectory(prefix="amail-", dir="/tmp") as folder:
        path = str(Path(folder) / "app.sock")
        url = "unix://" + path
        proc = subprocess.Popen(
            [cli, "app-server", "--listen", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 12
            while not os.path.exists(path):
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("App-server unavailable")
                time.sleep(0.05)
            with closing(socket.socket(socket.AF_UNIX)) as sock:
                sock.settimeout(15)
                sock.connect(path)
                with closing(
                    websocket.create_connection(
                        "ws://localhost/", socket=sock, timeout=15, suppress_origin=True
                    )
                ) as ws:
                    yield Server(cli, url, ws)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
