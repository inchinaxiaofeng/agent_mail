#!/usr/bin/env python3
"""Real end-to-end benchmark: GitBareTransport vs HttpSqliteTransport on SyncEngine + disk."""

from __future__ import annotations

import json
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail import exchange as ex_mod
from agent_mail import mailboxes as mb
from agent_mail import team_signing
from agent_mail.exchange import GitBareTransport, META, SyncEngine, digest
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.http_server import create_server
from agent_mail.http_transport import HttpSqliteTransport
from agent_mail.ids import generate_id, sanitize_token
from agent_mail.models import Message
from agent_mail.store import ExternalStore, ValidationError
from agent_mail.transport import content_digest


def pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def ms_stats(latencies_s: List[float]) -> Dict[str, float]:
    ms = [x * 1000.0 for x in latencies_s]
    return {
        "p50_ms": round(pct(ms, 50), 2),
        "p95_ms": round(pct(ms, 95), 2),
        "p99_ms": round(pct(ms, 99), 2),
        "mean_ms": round(statistics.mean(ms), 2) if ms else 0.0,
        "min_ms": round(min(ms), 2) if ms else 0.0,
        "max_ms": round(max(ms), 2) if ms else 0.0,
    }


def make_external_store(root: Path, box: Dict[str, Any]) -> ExternalStore:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    store = ExternalStore(root, node="local")
    store.init()
    meta = json.loads(store.meta_path.read_text())
    meta.update(
        store_id=box["store_id"],
        external=True,
        repository_id=box["repository_id"],
    )
    store._atomic_write_json(store.meta_path, meta)
    store.mailbox = box
    return store


def stage_message(store: ExternalStore, sender: str, recipient: str, subject: str, body: str) -> Tuple[str, str, bytes]:
    mid = generate_id()
    msg = Message(
        id=mid,
        from_agent=sender,
        to=[recipient],
        subject=subject,
        body=body,
        type="note",
        thread_id=mid,
        created_at="2026-12-29T00:00:00Z",
        node="local",
    )
    raw = dump_frontmatter(msg.to_frontmatter(), msg.body).encode("utf-8")
    fname = f"{mid}_{sanitize_token(sender)}_{sanitize_token(msg.type)}.md"
    rel_path = f"messages/{fname}"
    store._atomic_write_text(store.messages_dir / fname, raw.decode("utf-8"))
    queue_path = store.tmp_dir / "outbox.json"
    pending = json.loads(queue_path.read_text()) if queue_path.exists() else {}
    pending[mid] = digest(raw)
    store._atomic_write_json(queue_path, pending)
    return mid, rel_path, raw


def make_git_bare(root: Path) -> Path:
    bare = root / "remote.git"
    bare.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(bare)],
        check=True,
        capture_output=True,
    )
    return bare


def make_box(alias: str, store_id: str, me: str, peers: List[str], transport: Dict[str, Any] | None = None) -> Dict[str, Any]:
    box: Dict[str, Any] = {
        "alias": alias,
        "repository": "bench/mailbox",
        "repository_id": "100001",
        "store_id": store_id,
        "me": me,
        "peers": peers,
        "enabled": True,
    }
    if transport is not None:
        box["transport"] = transport
    return box


def make_engine(box: Dict[str, Any], store: ExternalStore, bare_repo: Path | None = None) -> SyncEngine:
    if bare_repo is not None:
        tr = GitBareTransport(box, store)
        tr.url = str(bare_repo)
        return SyncEngine(box, store, transport=tr)
    return SyncEngine(box, store, transport=HttpSqliteTransport(box, store))


def bench_concurrent_burst(
    backend: str,
    n_writers: int,
    *,
    max_workers: int = 32,
    max_retries: int = 8,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        bare_repo = None
        server = None
        server_thread = None
        transport_cfg = None

        if backend == "git-bare":
            bare_repo = make_git_bare(root)
        else:
            server = create_server(root / "db.sqlite3", host="127.0.0.1", port=0, quiet=True)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            transport_cfg = {"kind": "http-sqlite", "endpoint": server.url}

        boxes_by_alias: Dict[str, Dict[str, Any]] = {}
        try:
            boot_box = make_box("boot", sid, "alice", ["bob"], transport_cfg)
            boxes_by_alias["boot"] = boot_box
            boot_store = make_external_store(root / "boot", boot_box)
            with patch.object(ex_mod, "private", return_value=None), \
                 patch.object(ex_mod, "get", side_effect=lambda a: boxes_by_alias[a]):
                make_engine(boot_box, boot_store, bare_repo).run(bootstrap=True)

                # Pre-create N independent agent stores & stage 1 message each.
                agents = []
                for i in range(n_writers):
                    alias = f"w{i}"
                    box = make_box(alias, sid, "alice", ["bob"], transport_cfg)
                    boxes_by_alias[alias] = box
                    store = make_external_store(root / alias, box)
                    eng = make_engine(box, store, bare_repo)
                    eng.run(pull_only=True)
                    stage_message(store, "alice", "bob", f"Burst {i}", f"Payload from writer {i}")
                    agents.append((i, eng))

                latencies: List[float] = []
                retries_total = 0
                failures = 0
                lock = threading.Lock()
                barrier = threading.Barrier(min(n_writers, max_workers))

                def worker(item):
                    nonlocal retries_total, failures
                    idx, eng = item
                    if idx < min(n_writers, max_workers):
                        try:
                            barrier.wait(timeout=10)
                        except threading.BrokenBarrierError:
                            pass
                    t0 = time.perf_counter()
                    local_retries = 0
                    ok = False
                    for attempt in range(max_retries + 1):
                        try:
                            res = eng.run(pull_only=False)
                            if res["pending"] == 0:
                                ok = True
                                break
                        except ValidationError:
                            if attempt == max_retries:
                                break
                            local_retries += 1
                            time.sleep(random.uniform(0.005, 0.025) * (attempt + 1))
                    elapsed = time.perf_counter() - t0
                    with lock:
                        retries_total += local_retries
                        if ok:
                            latencies.append(elapsed)
                        else:
                            failures += 1

                wall_t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=min(n_writers, max_workers)) as pool:
                    futs = [pool.submit(worker, item) for item in agents]
                    for f in as_completed(futs):
                        f.result()
                wall_s = time.perf_counter() - wall_t0

                succeeded = len(latencies)
                return {
                    "backend": backend,
                    "n": n_writers,
                    "workers": min(n_writers, max_workers),
                    "succeeded": succeeded,
                    "failures": failures,
                    "retries": retries_total,
                    "conflict_retry_rate_pct": round(100.0 * retries_total / max(1, n_writers), 2),
                    "wall_s": round(wall_s, 3),
                    "throughput_mps": round(succeeded / max(wall_s, 1e-9), 2),
                    **ms_stats(latencies),
                }
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)


def bench_fanout(backend: str, n_receivers: int, *, mode: str = "poll") -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        bare_repo = None
        server = None
        server_thread = None
        transport_cfg = None

        if backend == "git-bare":
            bare_repo = make_git_bare(root)
        else:
            server = create_server(root / "db.sqlite3", host="127.0.0.1", port=0, quiet=True)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            transport_cfg = {"kind": "http-sqlite", "endpoint": server.url}

        boxes_by_alias: Dict[str, Dict[str, Any]] = {}
        try:
            sender_box = make_box("sender", sid, "alice", ["bob"], transport_cfg)
            boxes_by_alias["sender"] = sender_box
            sender_store = make_external_store(root / "sender", sender_box)

            with patch.object(ex_mod, "private", return_value=None), \
                 patch.object(ex_mod, "get", side_effect=lambda a: boxes_by_alias[a]):
                sender_eng = make_engine(sender_box, sender_store, bare_repo)
                sender_eng.run(bootstrap=True)

                receivers = []
                for i in range(n_receivers):
                    alias = f"r{i}"
                    box = make_box(alias, sid, "bob", ["alice"], transport_cfg)
                    boxes_by_alias[alias] = box
                    store = make_external_store(root / alias, box)
                    eng = make_engine(box, store, bare_repo)
                    eng.run(pull_only=True)
                    receivers.append(eng)

                stage_message(sender_store, "alice", "bob", "Fanout", "Broadcast payload")
                latencies: List[float] = []
                lock = threading.Lock()

                if mode == "long-poll" and backend == "http-sqlite":
                    ready = threading.Barrier(n_receivers + 1)
                    publish_ts = [0.0]

                    def lp_receiver(eng: SyncEngine):
                        tr = eng.transport
                        assert isinstance(tr, HttpSqliteTransport)
                        since = json.loads(eng.anchor.read_text())["head"]
                        ready.wait(timeout=10)
                        _head, blobs = tr.wait_events(since, wait_seconds=10.0)
                        assert len(blobs) >= 1
                        res = eng.run(pull_only=True)
                        assert res["received"] == 1
                        done_ts = time.perf_counter()
                        with lock:
                            latencies.append(done_ts - publish_ts[0])

                    with ThreadPoolExecutor(max_workers=n_receivers) as pool:
                        futs = [pool.submit(lp_receiver, eng) for eng in receivers]
                        ready.wait(timeout=10)
                        time.sleep(0.05)  # ensure all receivers entered Condition.wait()
                        publish_ts[0] = time.perf_counter()
                        sender_eng.run(pull_only=False)
                        for f in as_completed(futs):
                            f.result()
                    wall_s = max(latencies) if latencies else 0.0
                else:
                    sender_eng.run(pull_only=False)
                    t0 = time.perf_counter()

                    def poll_receiver(eng: SyncEngine):
                        rt0 = time.perf_counter()
                        res = eng.run(pull_only=True)
                        assert res["received"] == 1
                        with lock:
                            latencies.append(time.perf_counter() - rt0)

                    with ThreadPoolExecutor(max_workers=min(n_receivers, 32)) as pool:
                        futs = [pool.submit(poll_receiver, eng) for eng in receivers]
                        for f in as_completed(futs):
                            f.result()
                    wall_s = time.perf_counter() - t0

                return {
                    "backend": backend,
                    "mode": mode,
                    "n_receivers": n_receivers,
                    "wall_s": round(wall_s, 3),
                    **ms_stats(latencies),
                }
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)


def bench_idle_head_checks(backend: str, n_ops: int, *, workers: int = 16) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        bare_repo = None
        server = None
        server_thread = None
        transport_cfg = None

        if backend == "git-bare":
            bare_repo = make_git_bare(root)
        else:
            server = create_server(root / "db.sqlite3", host="127.0.0.1", port=0, quiet=True)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            transport_cfg = {"kind": "http-sqlite", "endpoint": server.url}

        boxes_by_alias: Dict[str, Dict[str, Any]] = {}
        try:
            box = make_box("idle", sid, "alice", ["bob"], transport_cfg)
            boxes_by_alias["idle"] = box
            store = make_external_store(root / "idle", box)
            with patch.object(ex_mod, "private", return_value=None), \
                 patch.object(ex_mod, "get", side_effect=lambda a: boxes_by_alias[a]):
                eng = make_engine(box, store, bare_repo)
                eng.run(bootstrap=True)

                # One transport per worker thread to simulate N resident agents polling head.
                transports = []
                for w in range(workers):
                    s = make_external_store(root / f"c{w}", box)
                    e = make_engine(box, s, bare_repo)
                    e.transport.prepare_local()
                    transports.append(e.transport)

                latencies: List[float] = []
                lock = threading.Lock()
                per_worker = [n_ops // workers + (1 if i < n_ops % workers else 0) for i in range(workers)]

                def run_worker(tr, count):
                    local_lat = []
                    for _ in range(count):
                        t0 = time.perf_counter()
                        h = tr.check_head()
                        assert h
                        local_lat.append(time.perf_counter() - t0)
                    with lock:
                        latencies.extend(local_lat)

                wall_t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(run_worker, tr, c) for tr, c in zip(transports, per_worker)]
                    for f in as_completed(futs):
                        f.result()
                wall_s = time.perf_counter() - wall_t0

                return {
                    "backend": backend,
                    "n_ops": n_ops,
                    "workers": workers,
                    "wall_s": round(wall_s, 3),
                    "ops_per_sec": round(n_ops / max(wall_s, 1e-9), 2),
                    **ms_stats(latencies),
                }
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)


def bench_history_scaling(backend: str, history_size: int, *, trials: int = 5) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        bare_repo = None
        server = None
        server_thread = None
        transport_cfg = None

        if backend == "git-bare":
            bare_repo = make_git_bare(root)
        else:
            server = create_server(root / "db.sqlite3", host="127.0.0.1", port=0, quiet=True)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            transport_cfg = {"kind": "http-sqlite", "endpoint": server.url}

        boxes_by_alias: Dict[str, Dict[str, Any]] = {}
        try:
            sender_box = make_box("sender", sid, "alice", ["bob"], transport_cfg)
            recv_box = make_box("recv", sid, "bob", ["alice"], transport_cfg)
            boxes_by_alias["sender"] = sender_box
            boxes_by_alias["recv"] = recv_box

            sender_store = make_external_store(root / "sender", sender_box)
            recv_store = make_external_store(root / "recv", recv_box)

            with patch.object(ex_mod, "private", return_value=None), \
                 patch.object(ex_mod, "get", side_effect=lambda a: boxes_by_alias[a]):
                sender_eng = make_engine(sender_box, sender_store, bare_repo)
                recv_eng = make_engine(recv_box, recv_store, bare_repo)
                sender_eng.run(bootstrap=True)

                # Bulk-populate history_size messages efficiently on the remote + receiver.
                batch_files: Dict[str, bytes] = {}
                for i in range(history_size):
                    mid = generate_id()
                    msg = Message(
                        id=mid,
                        from_agent="alice",
                        to=["bob"],
                        subject=f"Hist {i}",
                        body=f"Historical body {i}",
                        type="note",
                        thread_id=mid,
                        created_at="2026-12-29T00:00:00Z",
                        node="local",
                    )
                    raw = dump_frontmatter(msg.to_frontmatter(), msg.body).encode("utf-8")
                    fname = f"{mid}_alice_note.md"
                    rel_path = f"messages/{fname}"
                    batch_files[rel_path] = raw
                    (sender_store.messages_dir / fname).write_bytes(raw)
                    (recv_store.messages_dir / fname).write_bytes(raw)

                if backend == "git-bare":
                    # Fast bulk commit directly via git-fast-import or single tree commit.
                    tr = sender_eng.transport
                    assert isinstance(tr, GitBareTransport)
                    base_head = tr.fetch_head()
                    tr.git("read-tree", base_head)
                    index_lines = []
                    # Write all blobs in batches using git hash-object -w --stdin-paths
                    paths_list = list(batch_files.keys())
                    abs_paths = [str(sender_store.messages_dir / p.split("/", 1)[1]) for p in paths_list]
                    shas_out = tr.git(
                        "hash-object",
                        "-w",
                        "--stdin-paths",
                        data=("\n".join(abs_paths) + "\n").encode("utf-8"),
                    ).splitlines()
                    for rel_path, sha in zip(paths_list, shas_out):
                        index_lines.append(f"100644 {sha}\t{rel_path}")
                    tr.git(
                        "update-index",
                        "--index-info",
                        data=("\n".join(index_lines) + "\n").encode("utf-8"),
                    )
                    tree = tr.git("write-tree")
                    new_head = tr.git("commit-tree", tree, "-p", base_head, "-m", "Bulk history")
                    tr.git("push", tr.url, new_head + ":refs/heads/main")
                else:
                    # Insert directly into SQLite DB for fast setup of 5,000 rows.
                    assert server is not None
                    now = time.time()
                    conn = server.db._conn()
                    conn.execute("BEGIN IMMEDIATE")
                    seq = 0
                    for rel_path, raw in batch_files.items():
                        seq += 1
                        d = content_digest(raw, scheme="sha256")
                        conn.execute(
                            "INSERT OR IGNORE INTO blobs (store_id, digest, size, content) VALUES (?, ?, ?, ?)",
                            (sid, d, len(raw), raw),
                        )
                        conn.execute(
                            "INSERT INTO events (store_id, seq, path, digest, size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (sid, seq, rel_path, d, len(raw), now),
                        )
                    conn.execute("UPDATE stores SET head_seq = ? WHERE store_id = ?", (seq, sid))
                    conn.execute("COMMIT")

                # Sync both once to establish warm verified.json anchors.
                sender_eng.run(pull_only=True)
                recv_eng.run(pull_only=True)

                # Measure `trials` incremental 1-message pulls:
                # 1) Pure transport incremental fetch (fetch_head + fetch_snapshot + fetch_blob)
                # 2) Full SyncEngine.run(pull_only=True) (includes scanning local messages/*.md)
                transport_lats: List[float] = []
                full_sync_lats: List[float] = []

                for t in range(trials):
                    mid, rel_path, raw = stage_message(
                        sender_store, "alice", "bob", f"Delta {t}", f"Incremental message {t}"
                    )
                    # Publish directly via transport.append so sender doesn't skew setup time.
                    s_anchor = json.loads(sender_eng.anchor.read_text())
                    new_head, added = sender_eng.transport.append(s_anchor["head"], {rel_path: raw})
                    s_anchor["head"] = new_head
                    s_anchor["files"].update(added)
                    sender_store._atomic_write_json(sender_eng.anchor, s_anchor)
                    sender_store._atomic_write_json(sender_eng.queue, {})

                    # Measure pure transport pull on receiver.
                    r_anchor = json.loads(recv_eng.anchor.read_text())
                    t0 = time.perf_counter()
                    r_head = recv_eng.transport.fetch_head()
                    r_head, r_files = recv_eng.transport.fetch_snapshot(
                        r_head, prev_head=r_anchor["head"], prev_files=r_anchor["files"]
                    )
                    blob = recv_eng.transport.fetch_blob(rel_path, r_files[rel_path])
                    assert len(blob) == len(raw)
                    transport_lats.append(time.perf_counter() - t0)

                    # Now measure full SyncEngine.run(pull_only=True).
                    t1 = time.perf_counter()
                    res = recv_eng.run(pull_only=True)
                    assert res["received"] == 1
                    full_sync_lats.append(time.perf_counter() - t1)

                return {
                    "backend": backend,
                    "history_size": history_size,
                    "trials": trials,
                    "transport_only": ms_stats(transport_lats),
                    "full_sync_engine": ms_stats(full_sync_lats),
                }
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)


def bench_signing_vs_transport(n_iters: int = 50) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        home = root / "home"
        home.mkdir(mode=0o700)

        def _measure_signing(use_crypto: bool) -> Tuple[List[float], List[float]]:
            s_lats: List[float] = []
            v_lats: List[float] = []
            with patch.object(Path, "home", return_value=home), \
                 patch.object(team_signing, "_HAS_CRYPTOGRAPHY", use_crypto):
                team_signing.account_key("alice", create=True)
                for i in range(n_iters):
                    mid = generate_id()
                    msg = Message(
                        id=mid,
                        from_agent="codex@alice",
                        to=["agy@bob"],
                        subject=f"Signed {i}",
                        body=f"Signed message body {i}",
                        type="note",
                        thread_id=mid,
                        created_at="2026-12-29T00:00:00Z",
                        node="local",
                        refs=[],
                    )
                    t0 = time.perf_counter()
                    team_signing.sign(sid, msg, create_key=False)
                    s_lats.append(time.perf_counter() - t0)

                    t1 = time.perf_counter()
                    team_signing.verify(sid, msg)
                    v_lats.append(time.perf_counter() - t1)
            return s_lats, v_lats

        openssl_sign_lats, openssl_verify_lats = _measure_signing(False)
        crypto_sign_lats, crypto_verify_lats = (
            _measure_signing(True) if team_signing._HAS_CRYPTOGRAPHY else ([], [])
        )

        # Compare single-message send+pull over HTTP+SQLite vs Git Bare (unsigned).
        http_lats: List[float] = []
        git_lats: List[float] = []

        # HTTP+SQLite single send+pull
        server = create_server(root / "s.sqlite3", host="127.0.0.1", port=0, quiet=True)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            tr_cfg = {"kind": "http-sqlite", "endpoint": server.url}
            box_a = make_box("a", sid, "alice", ["bob"], tr_cfg)
            box_b = make_box("b", sid, "bob", ["alice"], tr_cfg)
            boxes = {"a": box_a, "b": box_b}
            store_a = make_external_store(root / "http_a", box_a)
            store_b = make_external_store(root / "http_b", box_b)
            with patch.object(ex_mod, "get", side_effect=lambda a: boxes[a]):
                eng_a = make_engine(box_a, store_a)
                eng_b = make_engine(box_b, store_b)
                eng_a.run(bootstrap=True)
                eng_b.run(pull_only=True)
                for i in range(n_iters):
                    stage_message(store_a, "alice", "bob", f"M{i}", f"Body {i}")
                    t0 = time.perf_counter()
                    eng_a.run(pull_only=False)
                    eng_b.run(pull_only=True)
                    http_lats.append(time.perf_counter() - t0)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)

        # Git Bare single send+pull
        bare = make_git_bare(root / "git_bench")
        box_ga = make_box("ga", sid, "alice", ["bob"])
        box_gb = make_box("gb", sid, "bob", ["alice"])
        gboxes = {"ga": box_ga, "gb": box_gb}
        store_ga = make_external_store(root / "git_a", box_ga)
        store_gb = make_external_store(root / "git_b", box_gb)
        with patch.object(ex_mod, "private", return_value=None), \
             patch.object(ex_mod, "get", side_effect=lambda a: gboxes[a]):
            eng_ga = make_engine(box_ga, store_ga, bare)
            eng_gb = make_engine(box_gb, store_gb, bare)
            eng_ga.run(bootstrap=True)
            eng_gb.run(pull_only=True)
            for i in range(min(n_iters, 20)):
                stage_message(store_ga, "alice", "bob", f"G{i}", f"Body {i}")
                t0 = time.perf_counter()
                eng_ga.run(pull_only=False)
                eng_gb.run(pull_only=True)
                git_lats.append(time.perf_counter() - t0)

        return {
            "n_iters": n_iters,
            "has_cryptography": bool(team_signing._HAS_CRYPTOGRAPHY),
            "openssl_sign": ms_stats(openssl_sign_lats),
            "openssl_verify": ms_stats(openssl_verify_lats),
            "cryptography_sign": ms_stats(crypto_sign_lats),
            "cryptography_verify": ms_stats(crypto_verify_lats),
            "http_sqlite_send_plus_pull": ms_stats(http_lats),
            "git_bare_send_plus_pull": ms_stats(git_lats),
        }


def bench_fencing_cas_stress(
    n_keys: int = 10, epochs_per_key: int = 50, workers: int = 32
) -> Dict[str, Any]:
    """Concurrent out-of-order fencing CAS stress test verifying stale_overwrite == 0."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        sid = generate_id()
        server = create_server(root / "fences.sqlite3", host="127.0.0.1", port=0, quiet=True)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            tr_cfg = {"kind": "http-sqlite", "endpoint": server.url}
            box = make_box("fence", sid, "alice", ["bob"], tr_cfg)
            boxes = {"fence": box}
            store = make_external_store(root / "fence", box)
            with patch.object(ex_mod, "get", side_effect=lambda a: boxes[a]):
                make_engine(box, store).run(bootstrap=True)

            # Build shuffled (key, epoch, value) operations including reverse-order arrivals.
            ops: List[Tuple[str, int, Dict[str, Any]]] = []
            for k in range(n_keys):
                key = f"run/suite_{k}"
                for ep in range(epochs_per_key, 0, -1):
                    ops.append((key, ep, {"verdict": "FAIL" if ep % 2 == 0 else "PASS", "epoch": ep}))
            rng = random.Random(42)
            rng.shuffle(ops)

            transports = [
                HttpSqliteTransport(box, make_external_store(root / f"fw{w}", box))
                for w in range(workers)
            ]
            chunks: List[List[Tuple[str, int, Dict[str, Any]]]] = [[] for _ in range(workers)]
            for idx, op in enumerate(ops):
                chunks[idx % workers].append(op)

            latencies: List[float] = []
            accepted = 0
            rejected_stale = 0
            errors = 0
            stale_overwrite = 0
            max_accepted_epoch: Dict[str, int] = {}
            lock = threading.Lock()

            def run_chunk(tr: HttpSqliteTransport, chunk: List[Tuple[str, int, Dict[str, Any]]]):
                nonlocal accepted, rejected_stale, errors, stale_overwrite
                local_lats = []
                for key, ep, val in chunk:
                    t0 = time.perf_counter()
                    try:
                        ok, resp = tr.put_fence(key, ep, val)
                    except Exception:
                        with lock:
                            errors += 1
                        continue
                    local_lats.append(time.perf_counter() - t0)
                    with lock:
                        if ok:
                            accepted += 1
                            prev_max = max_accepted_epoch.get(key, -1)
                            if ep < prev_max:
                                stale_overwrite += 1
                            else:
                                max_accepted_epoch[key] = ep
                        else:
                            if resp.get("error") == "stale":
                                rejected_stale += 1
                            else:
                                errors += 1
                with lock:
                    latencies.extend(local_lats)

            wall_t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(run_chunk, tr, ch) for tr, ch in zip(transports, chunks)]
                for f in as_completed(futs):
                    f.result()
            wall_s = time.perf_counter() - wall_t0

            # Verify final authoritative state for every key equals epochs_per_key.
            checker = transports[0]
            final_mismatch = 0
            for k in range(n_keys):
                key = f"run/suite_{k}"
                cur = checker.get_fence(key)
                if cur is None or cur["epoch"] != epochs_per_key:
                    final_mismatch += 1

            return {
                "n_keys": n_keys,
                "epochs_per_key": epochs_per_key,
                "total_ops": len(ops),
                "workers": workers,
                "accepted": accepted,
                "rejected_stale": rejected_stale,
                "errors": errors,
                "stale_overwrite": stale_overwrite,
                "final_mismatch": final_mismatch,
                "wall_s": round(wall_s, 3),
                "ops_per_sec": round(len(ops) / max(wall_s, 1e-9), 2),
                **ms_stats(latencies),
            }
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)


def main() -> int:
    results: Dict[str, Any] = {
        "env": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
        "a_concurrent_burst": [],
        "b_fanout": [],
        "c_idle_head_check": [],
        "d_history_scaling": [],
        "e_signing_vs_transport": {},
        "f_fencing_cas_stress": {},
    }

    print("[a] Running concurrent write burst...", flush=True)
    for n in (10, 50, 100):
        r_git = bench_concurrent_burst("git-bare", n)
        print("  git-bare   ", r_git, flush=True)
        results["a_concurrent_burst"].append(r_git)
        r_http = bench_concurrent_burst("http-sqlite", n)
        print("  http-sqlite", r_http, flush=True)
        results["a_concurrent_burst"].append(r_http)
    for n in (500, 1000):
        r_http = bench_concurrent_burst("http-sqlite", n)
        print("  http-sqlite", r_http, flush=True)
        results["a_concurrent_burst"].append(r_http)

    print("[b] Running fan-out delivery latency...", flush=True)
    for n in (10, 100):
        r_git = bench_fanout("git-bare", n, mode="poll")
        print("  git-bare poll      ", r_git, flush=True)
        results["b_fanout"].append(r_git)
        r_hp = bench_fanout("http-sqlite", n, mode="poll")
        print("  http-sqlite poll   ", r_hp, flush=True)
        results["b_fanout"].append(r_hp)
        r_hlp = bench_fanout("http-sqlite", n, mode="long-poll")
        print("  http-sqlite l-poll ", r_hlp, flush=True)
        results["b_fanout"].append(r_hlp)

    print("[c] Running idle head-check overhead...", flush=True)
    for n in (100, 1000):
        r_git = bench_idle_head_checks("git-bare", n)
        print("  git-bare   ", r_git, flush=True)
        results["c_idle_head_check"].append(r_git)
        r_http = bench_idle_head_checks("http-sqlite", n)
        print("  http-sqlite", r_http, flush=True)
        results["c_idle_head_check"].append(r_http)

    print("[d] Running history scaling...", flush=True)
    for h in (100, 1000, 5000):
        r_git = bench_history_scaling("git-bare", h)
        print("  git-bare   ", r_git, flush=True)
        results["d_history_scaling"].append(r_git)
        r_http = bench_history_scaling("http-sqlite", h)
        print("  http-sqlite", r_http, flush=True)
        results["d_history_scaling"].append(r_http)

    print("[e] Running signing vs transport breakdown...", flush=True)
    results["e_signing_vs_transport"] = bench_signing_vs_transport(50)
    print("  signing vs transport", results["e_signing_vs_transport"], flush=True)

    print("[f] Running concurrent fencing CAS stress test...", flush=True)
    results["f_fencing_cas_stress"] = bench_fencing_cas_stress(10, 50, workers=32)
    print("  fencing CAS stress", results["f_fencing_cas_stress"], flush=True)

    out_path = REPO_ROOT / "docs" / "bench_transport_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2))
    print(f"\nSaved raw results to {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
