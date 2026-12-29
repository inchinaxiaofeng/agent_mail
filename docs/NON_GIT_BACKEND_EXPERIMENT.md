# Non-Git Backend PoC & Benchmark Report (`GitBareTransport` vs `HttpSqliteTransport`)

## 1. Objective & Architecture Summary

This PoC decouples AgentMail's external/team mailbox synchronization from Git while preserving 100% backwards compatibility with existing `Exchange`, CLI, MCP, Web, Desktop, and `team_signing.py` (Ed25519) layers.

- **Transport abstraction** (`agent_mail/transport.py`): `MailboxTransport` Protocol, `RemoteBlob`, `SyncResult`, dual-scheme digests (`sha256:<64-hex>` + legacy 40-hex Git blob SHA-1 via `content_digest` / `verify_digest`), and `get_transport(box, store)` factory.
- **SyncEngine refactor** (`agent_mail/exchange.py`): Extracted transport-agnostic `SyncEngine` and `GitBareTransport` from `Exchange`, keeping `Exchange` as a 100% backwards-compatible facade.
- **Stdlib HTTP+SQLite WAL server** (`agent_mail/http_server.py`): `ThreadingHTTPServer` (`request_queue_size=256`, HTTP/1.1 keep-alive) + SQLite WAL (`synchronous=NORMAL`, `busy_timeout=5000`), `BEGIN IMMEDIATE` append-only writes with idempotent `(store_id, path, digest)` dedup (200), conflict rejection (409), SHA-256 verification (400), per-store `threading.Condition` long-poll wakeup, and optional bearer token auth.
- **Stdlib HTTP client** (`agent_mail/http_transport.py`): `HttpSqliteTransport` using `http.client` persistent connections, incremental `events?since=<seq>` snapshots, gap-safe concurrent writer head tracking, local quarantine blob caching, and `wait_events()` long-poll support.
- **Minimal downstream wiring**: `mailboxes.py` (optional `transport` config), `team_delivery.py` (`VerifiedInbox._verified_blob` supporting `sha256:` + Git SHA-1), `team_client.py` (`check_head()`), `mailbox_api.py` (`fetch_quarantined()`), `publish.py` (transport-aware digest scheme).

## 2. Environment & Methodology

- **Hardware / OS**: macOS (`arm64`, 10 CPU cores, Python `3.13.13`, stdlib-only).
- **Script**: `scripts/bench_transport.py` (raw JSON saved to `docs/bench_transport_results.json`).
- **Fairness & real work**:
  - Both backends execute real `SyncEngine` synchronization with real per-agent `ExternalStore` directories, disk writes (`messages/*.md`, `outbox.json`, `verified.json`), frontmatter parsing, and digest verification.
  - `GitBareTransport` runs against a local bare Git repository with `exchange.private` mocked out (no GitHub HTTPS API or SSH network latency — so Git Bare numbers represent the **best-case local-disk ceiling** for Git, not real remote GitHub latency).
  - `HttpSqliteTransport` runs against a live local `MailboxHTTPServer` over loopback TCP (`127.0.0.1`).
  - Benchmarks (a)–(d) isolate transport + `SyncEngine` cost using non-team mailboxes (no OpenSSL subprocesses); benchmark (e) explicitly isolates and measures `team_signing.py` OpenSSL 3 Ed25519 subprocess cost.

## 3. Benchmark Results

### (a) Concurrent Write Burst (N Independent Writers, up to 32 Worker Threads)

Git Bare writers retry up to 8 times with jittered backoff on `--force-with-lease` CAS conflicts; HTTP+SQLite writers append directly without CAS races.

| Backend | N Writers | Succeeded | Failures | Retries | Conflict/Retry Rate | Wall (s) | Throughput (msg/s) | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Git Bare | 10 | 9 | 1 | 44 | 440.0% | 3.554 | 2.53 | 1,859.83 | 3,382.69 | 3,518.95 |
| HTTP+SQLite | 10 | 10 | 0 | 0 | 0.0% | 0.012 | **867.43** | **9.75** | 10.77 | 10.87 |
| Git Bare | 50 | 18 | 32 | 334 | 668.0% | 24.946 | 0.72 | 7,906.31 | 16,241.73 | 16,939.56 |
| HTTP+SQLite | 50 | 50 | 0 | 0 | 0.0% | 0.126 | **397.53** | **69.71** | 98.97 | 100.35 |
| Git Bare | 100 | 29 | 71 | 674 | 674.0% | 68.800 | 0.42 | 11,695.80 | 27,871.49 | 31,033.67 |
| HTTP+SQLite | 100 | 100 | 0 | 0 | 0.0% | 0.880 | **113.61** | **213.12** | 540.34 | 552.29 |
| HTTP+SQLite | 500 | 500 | 0 | 0 | 0.0% | 52.224 | 9.57 | 3,251.69 | 7,074.35 | 7,504.78 |
| HTTP+SQLite | 1,000 | 1,000 | 0 | 0 | 0.0% | 238.077 | 4.20 | 7,459.13 | 19,754.05 | 21,147.07 |

**Key takeaway**: Git Bare suffers catastrophic CAS thrashing at N=50–100 (64–71% hard failures after 8 retries, 0.42 msg/s). HTTP+SQLite achieves **0 conflicts and 0 failures up to N=1,000**, with **270x–552x higher throughput** at N=10–100. However, HTTP+SQLite throughput degrades quadratically from N=100 to N=1,000 (see Bottleneck #1 below).

### (b) Fan-Out Delivery Latency (1 Sender -> N Receivers)

| Backend | Mode | N Receivers | Wall (s) | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| Git Bare | poll | 10 | 0.266 | 256.59 | 258.97 | 259.42 | 259.53 |
| HTTP+SQLite | poll | 10 | 0.014 | **12.87** | 13.31 | 13.36 | 13.37 |
| HTTP+SQLite | long-poll | 10 | 0.038 | 36.83 | 37.60 | 37.66 | 37.67 |
| Git Bare | poll | 100 | 2.209 | 675.10 | 878.87 | 980.78 | 1,006.67 |
| HTTP+SQLite | poll | 100 | 0.107 | **30.68** | 40.15 | 42.81 | 43.26 |
| HTTP+SQLite | long-poll | 100 | 0.113 | 108.32 | 112.79 | 112.96 | 112.98 |

**Key takeaway**: At N=100 receivers, HTTP+SQLite delivers to all 100 agents in **~110 ms wall time** (~20x faster than Git Bare's 2.21s), and long-poll delivers instant push-like wakeup (~108 ms P50 across 100 concurrent listeners) without paying a 5–20s polling interval.

### (c) Idle Head-Check Overhead (`check_head`, 16 Workers)

| Backend | Ops | Wall (s) | Ops/sec | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| Git Bare (`git ls-remote`) | 100 | 0.388 | 257.92 | 49.81 | 92.30 | 111.81 |
| HTTP+SQLite (`GET /head`) | 100 | 0.020 | **5,081.44** | **1.82** | 8.23 | 12.01 |
| Git Bare (`git ls-remote`) | 1,000 | 3.470 | 288.20 | 51.74 | 80.75 | 97.81 |
| HTTP+SQLite (`GET /head`) | 1,000 | 0.162 | **6,163.75** | **2.31** | 4.42 | 6.49 |

**Key takeaway**: HTTP+SQLite sustains **6,164 head checks/sec** (21.4x Git Bare) at **2.31 ms P50**, easily supporting 1,000 resident agents.

### (d) History Scaling (Incremental 1-Message Pull, 5 Trials Each)

| Backend | Pre-existing Messages | Transport-Only P50 (ms) | Full `SyncEngine.run` P50 (ms) | Local Scan Overhead (ms) |
|---|---:|---:|---:|---:|
| Git Bare | 100 | 71.01 | 74.72 | 3.71 |
| HTTP+SQLite | 100 | **0.52** | 5.74 | 5.22 |
| Git Bare | 1,000 | 77.94 | 116.50 | 38.56 |
| HTTP+SQLite | 1,000 | **0.49** | 39.56 | 39.07 |
| Git Bare | 5,000 | 112.84 | 305.69 | 192.85 |
| HTTP+SQLite | 5,000 | **0.58** | 199.70 | **199.12 (99.7%)** |

**Key takeaway**: HTTP+SQLite incremental transport fetch is strictly **$O(\Delta)$ (~0.5 ms flat from 100 to 5,000 messages — 194x faster than Git Bare at 5,000)**. However, full `SyncEngine.run(pull_only=True)` still scales linearly with history size (~40 ms per 1,000 messages) because `SyncEngine` re-reads and re-parses every local `messages/*.md` file on disk on every sync.

### (e) Transport Cost vs `team_signing.py` OpenSSL Subprocess Cost (50 Iterations)

| Operation | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|
| `team_signing.sign()` (2 OpenSSL subprocesses) | 12.72 | 24.79 | 27.92 | 14.42 |
| `team_signing.verify()` (1 OpenSSL subprocess) | 6.70 | 12.10 | 15.97 | 7.58 |
| **Combined OpenSSL sign + verify** | **19.42** | — | — | **22.00** |
| HTTP+SQLite send + pull (unsigned) | **5.05** | 6.59 | 6.68 | 4.88 |
| Git Bare send + pull (unsigned) | 315.37 | 370.32 | 418.36 | 320.54 |

**Key takeaway**: Under Git Bare, OpenSSL signing/verifying (19.4 ms) was only **5.8%** of total latency. After moving to HTTP+SQLite (5.05 ms), **OpenSSL subprocess spawning becomes 79.4% of single-message end-to-end latency**.

## 4. Bottleneck Analysis & Next Optimization Targets

Removing Git exposed three distinct next-layer limiters (ordered by impact at 100–1,000 agents):

1. **#1 Bottleneck at Scale — `SyncEngine.run()` Full Local Rescan & Pull-Before-Push ($O(H)$ per sync / $O(N^2)$ per burst)**:
   - In benchmark (d) at 5,000 messages, **99.7% (199.1 ms / 199.7 ms)** of incremental pull time is spent in `SyncEngine.run()` calling `messages_dir.glob("*.md")`, reading every file's bytes, hashing it, and parsing frontmatter to rebuild the full thread graph.
   - In benchmark (a) at N=1,000 writers, because `SyncEngine.run()` pulls all prior messages before appending its own 1 message, N writers perform $\sim N(N-1)/2 \approx 500{,}000$ blob fetches + disk writes, dragging throughput from 867 msg/s (N=10) down to 4.2 msg/s (N=1,000).
   - **Fix**: (i) Persist a lightweight local metadata/thread index (or SQLite cache keyed by `(path, mtime_ns, size, digest)`) so `SyncEngine` only parses **new** incoming/local files instead of all $H$ files; (ii) allow `push_only` / decoupled append on append-only transports so writers don't pull all unrelated messages just to publish 1 message.
2. **#2 Bottleneck per Signed Message — `team_signing.py` OpenSSL Subprocess Spawning (79.4% of single-message latency)**:
   - Each `sign()` forks two `openssl` processes (`pkey` + `pkeyutl -sign`, 12.7 ms P50) and each `verify()` forks one (`pkeyutl -verify`, 6.7 ms P50).
   - **Fix**: Cache the derived public key per `(owner, mtime)` to cut `sign()` subprocesses in half immediately, and optionally load `libcrypto` via `ctypes` (still stdlib-only!) or `cryptography` when available to drop Ed25519 sign/verify from ~19 ms to <0.2 ms.
3. **#3 Server Fan-Out Efficiency**:
   - Currently each receiver fetches `/events` then N individual `GET /blobs/<digest>` calls. Supporting optional `include_blobs=1` (or batched blob fetch) on `/events` will cut roundtrips in half during burst catch-up.
