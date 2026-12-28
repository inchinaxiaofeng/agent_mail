"""Local Desktop queue shared by the internal listener and team mailboxes."""

import json
import logging
import os
import re
import socket
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path


class Busy(Exception):
    """The queue has not been touched. A later attempt is safe."""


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
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            obj = json.loads(self.ws.recv())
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
        cwd = Path(thread["cwd"])
        matches = (
            cwd.resolve() == Path(project).resolve()
            if os.path.isabs(project)
            else cwd.name == project
        )
        if (
            thread["id"] != sid
            or not matches
            or "archived_sessions" in Path(thread.get("path") or "").parts
            or thread.get("canAcceptDirectInput") is False
        ):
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
                if item["type"] == "userMessage"
                for part in item.get("content", [])
            )
            if (
                row.get("status") == "completed"
                and row.get("completedAt")
                and row.get("id")
                and row["id"] == last.get("id")
                and matches
            ):
                return row["id"]
            raise RuntimeError("No matching completed turn")
        raise TimeoutError("Turn completion")


@contextmanager
def private_server(cli):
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
