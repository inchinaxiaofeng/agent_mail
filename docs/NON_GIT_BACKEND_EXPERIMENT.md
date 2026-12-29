# Non-Git Backend PoC & Hardening Benchmark Report (`GitBareTransport` vs `HttpSqliteTransport`)

## 1. Objective & Architecture Summary

This work decouples AgentMail's external/team mailbox synchronization from Git while preserving 100% backwards compatibility with existing `Exchange`, CLI, MCP, Web, Desktop, and `team_signing.py` (Ed25519) layers, and hardens the HTTP+SQLite WAL transport against the scalability bottlenecks and protocol invariants identified in the R3 design review.

- **Transport abstraction** (`agent_mail/transport.py`): `MailboxTransport` Protocol, `RemoteBlob`, `SyncResult`, dual-scheme digests (`sha256:<64-hex>` + legacy 40-hex Git blob SHA-1 via `content_digest` / `verify_digest`), and `get_transport(box, store)` factory.
- **SyncEngine + incremental `_SyncCache` + fast push** (`agent_mail/exchange.py`, `agent_mail/team.py`):
  - Extracted transport-agnostic `SyncEngine` and `GitBareTransport` from `Exchange`, keeping `Exchange` as a 100% backwards-compatible facade.
  - Added a local thread-safe SQLite index (`tmp/sync-cache.sqlite3`) keyed by `(store_id, head, file_count)` so incremental pulls on `HttpSqliteTransport` parse, validate, and Ed25519-verify **only newly arrived delta blobs** ($O(\Delta)$) instead of rescanning all $H$ local files ($O(H)$), falling back cleanly to full verification on any cache miss or anchor rewind.
  - Decoupled append-only fast push (`_try_fast_push`) from full history pull on `HttpSqliteTransport` so $N$ concurrent writers issue $O(1)$ `POST /messages` each instead of $O(N^2)$ pull-before-push downloads, while gap-safe head tracking ensures subsequent pulls never skip peer messages.
- **Protocol invariants from R3 review** (`agent_mail/http_server.py`, `agent_mail/http_transport.py`):
  - **Server backup rollback guard**: Each bootstrapped store gets an immutable `store_generation` UUID4 returned on `/bootstrap`, `/head`, `/events`, `/manifest`, and `/messages`. `SyncEngine` persists `store_generation` in `verified.json` and fails closed if `store_generation` changes or `head` regresses (`head < prev_head`).
  - **Idempotent commit vs revocation (`v7/v8`)**: `POST /messages` checks idempotent `(store_id, path, digest)` dedup *before* `expected_membership_version` inside `BEGIN IMMEDIATE`, so a retry of an already-committed `v7` message after `v8` succeeds with `200 OK`, while a new stale `v7` send after `v8` fails with `409 stale_membership_version`.
  - **Thin monotonic fencing / CAS primitive**: Optional `PUT` / `GET /v1/stores/<store_id>/fences/<key>` (`WHERE epoch < ?`) returning `200` on advance or idempotent same-epoch/same-value retry and `409 stale` on outdated epoch, keeping all domain semantics outside AgentMail core.
- **Optional in-process Ed25519 fast path** (`agent_mail/team_signing.py`): Uses `cryptography` when installed (with in-process PEM key caching) and falls back cleanly to OpenSSL 3 subprocesses when unavailable; keys and signatures are 100% cross-compatible between both backends.

## 2. Environment & Methodology

- **Hardware / OS**: macOS (`arm64`, 10 CPU cores, Python `3.13.13`; core stdlib-only, optional `cryptography 50.0.2` tested alongside OpenSSL 3 fallback).
- **Script**: `scripts/bench_transport.py` (raw JSON saved to `docs/bench_transport_results.json`).
- **Fairness & verification (`benchmark-checklist`)**:
  - Both backends execute real `SyncEngine` synchronization with real per-agent `ExternalStore` directories, disk writes (`messages/*.md`, `outbox.json`, `verified.json`), frontmatter parsing, and digest verification.
  - `GitBareTransport` runs against a local bare Git repository with `exchange.private` mocked out (best-case local-disk ceiling, zero network latency).
  - `HttpSqliteTransport` runs against a live local `MailboxHTTPServer` over loopback TCP (`127.0.0.1`).
  - Every run records failure/error counts and validates received message counts or authoritative fence state (`errors = 0`, `stale_overwrite = 0`, `final_mismatch = 0`).

## 3. Before (`e7a265f`) vs After Comparison

| Metric (HTTP+SQLite) | Before (`e7a265f`) | After (Hardened) | Improvement | Limiter After |
|---|---:|---:|---:|---|
| **N=100 burst wall / throughput** | 0.880 s / 113.6 msg/s | **0.125 s / 797.4 msg/s** | **7.0x** | SQLite single-writer `BEGIN IMMEDIATE` + loopback HTTP |
| **N=100 burst P50 latency** | 213.12 ms | **36.30 ms** (range 22.85–58.06 ms) | **5.9x** | 32-worker queue behind SQLite write lock |
| **N=500 burst wall / throughput** | 52.224 s / 9.57 msg/s | **0.845 s / 591.9 msg/s** | **61.8x** | SQLite write lock + per-writer disk writes |
| **N=1,000 burst wall / throughput** | 238.077 s / 4.20 msg/s | **1.661 s / 602.1 msg/s** | **143.3x** | Flat ~600 msg/s (no longer $O(N^2)$) |
| **N=1,000 burst P50 latency** | 7,459.13 ms | **49.49 ms** (range 28.15–103.12 ms) | **150.7x** | 32-worker queue behind SQLite write lock |
| **H=100 incremental pull P50** (`SyncEngine.run`, 5 trials) | 5.74 ms | **1.02 ms** (range 1.01–1.07 ms) | **5.6x** | Loopback HTTP + atomic file writes |
| **H=1,000 incremental pull P50** (`SyncEngine.run`, 5 trials) | 39.56 ms | **1.62 ms** (range 1.43–1.76 ms) | **24.4x** | `verified.json` JSON serialize/write |
| **H=5,000 incremental pull P50** (`SyncEngine.run`, 5 trials) | 199.70 ms | **4.94 ms** (range 4.58–6.07 ms) | **40.4x** | `verified.json` (~650 KB) JSON read/write |
| **Ed25519 sign + verify P50** (50 iters) | 19.42 ms (OpenSSL 3) | **0.15 ms** (`cryptography`; OpenSSL 3 fallback intact) | **~129x** | In-process Ed25519 curve ops |
| **1-msg send + pull P50** (50 iters) | 5.05 ms | **2.46 ms** (range 2.00–9.57 ms) | **2.1x** | Loopback HTTP + atomic file writes |
| **Fencing CAS stress** (500 out-of-order PUTs, 32 workers) | N/A | **0.125 s / 3,986 ops/s**, `stale_overwrite=0`, `errors=0` | New | SQLite write lock |

## 4. Detailed Benchmark Results (After Hardening)

### (a) Concurrent Write Burst (N Independent Writers, up to 32 Worker Threads)

| Backend | N Writers | Succeeded | Failures | Retries | Conflict/Retry Rate | Wall (s) | Throughput (msg/s) | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Git Bare | 10 | 9 | 1 | 44 | 440.0% | 4.304 | 2.09 | 2,042.48 | 3,876.99 | 4,216.38 |
| HTTP+SQLite | 10 | 10 | 0 | 0 | 0.0% | 0.017 | **576.61** | **15.04** | 16.60 | 16.64 |
| Git Bare | 50 | 19 | 31 | 333 | 666.0% | 30.638 | 0.62 | 10,989.39 | 19,852.14 | 19,854.96 |
| HTTP+SQLite | 50 | 50 | 0 | 0 | 0.0% | 0.058 | **861.15** | **30.01** | 48.39 | 49.09 |
| Git Bare | 100 | 31 | 69 | 668 | 668.0% | 87.400 | 0.35 | 14,019.18 | 34,717.93 | 35,348.35 |
| HTTP+SQLite | 100 | 100 | 0 | 0 | 0.0% | 0.125 | **797.41** | **36.30** | 52.14 | 56.74 |
| HTTP+SQLite | 500 | 500 | 0 | 0 | 0.0% | 0.845 | **591.90** | **50.52** | 80.56 | 85.06 |
| HTTP+SQLite | 1,000 | 1,000 | 0 | 0 | 0.0% | 1.661 | **602.14** | **49.49** | 71.02 | 100.34 |

### (b) Fan-Out Delivery Latency (1 Sender -> N Receivers)

| Backend | Mode | N Receivers | Wall (s) | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| Git Bare | poll | 10 | 0.743 | 724.29 | 734.24 | 740.03 | 741.48 |
| HTTP+SQLite | poll | 10 | 0.031 | 27.84 | 29.66 | 29.90 | 29.96 |
| HTTP+SQLite | long-poll | 10 | 0.019 | **19.08** | 19.37 | 19.38 | 19.38 |
| Git Bare | poll | 100 | 4.864 | 1,566.32 | 2,055.51 | 2,223.34 | 2,255.51 |
| HTTP+SQLite | poll | 100 | 0.137 | **40.37** | 53.37 | 55.68 | 58.62 |
| HTTP+SQLite | long-poll | 100 | 0.130 | 125.73 | 130.21 | 130.27 | 130.29 |

### (c) Idle Head-Check Overhead (`check_head`, 16 Workers)

| Backend | Ops | Wall (s) | Ops/sec | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| Git Bare (`git ls-remote`) | 100 | 0.598 | 167.33 | 68.30 | 133.85 | 155.99 |
| HTTP+SQLite (`GET /head`) | 100 | 0.019 | **5,217.71** | **1.70** | 8.18 | 12.16 |
| Git Bare (`git ls-remote`) | 1,000 | 5.430 | 184.18 | 74.75 | 156.79 | 215.13 |
| HTTP+SQLite (`GET /head`) | 1,000 | 0.171 | **5,836.89** | **2.50** | 4.33 | 7.03 |

### (d) History Scaling (Incremental 1-Message Pull, 5 Trials Each)

| Backend | Pre-existing Messages | Transport-Only P50 (ms) | Full `SyncEngine.run` P50 (ms) | Full Sync Range (ms) |
|---|---:|---:|---:|---|
| Git Bare | 100 | 97.82 | 105.30 | 94.94–160.98 |
| HTTP+SQLite | 100 | **0.48** | **1.02** | 1.01–1.07 |
| Git Bare | 1,000 | 91.49 | 131.24 | 125.13–148.83 |
| HTTP+SQLite | 1,000 | **0.51** | **1.62** | 1.43–1.76 |
| Git Bare | 5,000 | 165.83 | 438.23 | 425.12–589.38 |
| HTTP+SQLite | 5,000 | **0.81** | **4.94** | 4.58–6.07 |

### (e) Signing Cost vs Transport Cost (50 Iterations)

| Operation | P50 (ms) | P95 (ms) | P99 (ms) | Range (ms) |
|---|---:|---:|---:|---|
| `team_signing.sign()` — OpenSSL 3 fallback | 18.54 | 20.44 | 23.47 | 16.17–25.38 |
| `team_signing.verify()` — OpenSSL 3 fallback | 9.65 | 10.96 | 12.06 | 8.11–12.63 |
| `team_signing.sign()` — optional `cryptography` | **0.10** | 0.34 | 1.67 | 0.09–2.67 |
| `team_signing.verify()` — optional `cryptography` | **0.05** | 0.15 | 0.84 | 0.05–1.42 |
| HTTP+SQLite send + pull (unsigned) | **2.46** | 6.73 | 8.54 | 2.00–9.57 |
| Git Bare send + pull (unsigned) | 443.38 | 526.80 | 583.95 | 362.30–598.24 |

### (f) Concurrent Out-of-Order Fencing CAS Stress Test

500 shuffled `PUT /v1/stores/<id>/fences/<key>` operations across 10 keys (epochs 1..50, including reverse arrival order) driven by 32 concurrent workers:

- **Accepted (200)**: 41
- **Rejected as stale (409)**: 459
- **Errors**: 0
- **`stale_overwrite`**: **0**
- **`final_mismatch`**: **0** (all 10 keys converged to epoch 50)
- **Wall / Throughput / Latency**: 0.125 s, **3,985.98 ops/s**, P50 **7.30 ms**, P95 **12.11 ms**, P99 **13.75 ms** (range 4.26–14.46 ms)
