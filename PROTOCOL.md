# remotefs wire protocol v1

Transport: TCP. Every message is a 4-byte big-endian unsigned length header followed by
that many bytes of UTF-8 JSON. Maximum message size: 64 MiB.

All requests carry `"v": 1` and an `"op"` name. All responses carry `"ok": true` plus
result fields, or `"ok": false` with `"code"` and `"message"`.

Binary payloads (`data`) are base64-encoded. Paths are UTF-8 strings relative to the
server root, always starting with `/`. Timestamps are integer nanoseconds.

## Handshake

Every client must send first (token may be null if the server runs without one):

```json
{"v": 1, "op": "hello", "token": "<secret>", "deps": {"remotefs": {"available": true, "version": "0.1.0"}, "pyfuse3": {"available": false, "version": null}}}
```

`deps` maps each requested package to its `careful_import` result
(`{"available": bool, "version": string|null}`; version is null when missing). The server replies
`{"ok": true, "deps": {...}}` with its own dependency status, or
`{"ok": false, "code": "auth_failed", ...}` and closes. Both sides compare the
`remotefs` major version and may fail with `version_mismatch`.

A peer that lacks a runtime dependency does not crash: it reports
`missing_dependency` (message format: `missing dependency <name> on host <hostname>`,
e.g. on stderr when started via ssh) so the caller can install it.

## Operations

| op | request fields | response fields |
|---|---|---|
| `ping` | — | `pong: true` |
| `stat` | `path` | `mode, size, mtime_ns, atime_ns, ctime_ns, nlink, uid, gid, rdev, ino, is_dir, is_symlink` |
| `list` | `path` | `entries: [string]` |
| `read` | `path, offset, size` | `data, size` (bytes read) |
| `write` | `path, offset, data` | `size` (bytes written) |
| `create` | `path, mode` | — |
| `truncate` | `path, length` | — |
| `mkdir` | `path, mode` | — |
| `unlink` | `path` | — |
| `rmdir` | `path` | — |
| `rename` | `src, dst` | — |
| `chmod` | `path, mode` | — |
| `utimens` | `path, atime_ns, mtime_ns` | — |
| `readlink` | `path` | `target` |
| `symlink` | `path, target` | — |
| `lock` | `path, owner, timeout` (seconds) | exclusive cooperative lock; fails with `locked` on timeout |
| `unlock` | `path, owner` | releases the lock; fails with `not_locked` if held by another owner |
| `open` | `path, mode` (`r`/`w`/`a`), `timeout`, `mode_bits`, `live` (bool) | returns `handle`, `size` |
| `close` | `handle` | closes the handle and releases its lock |
| `read` | `handle, offset, size` | handle-based read (see semantics below) |
| `write` | `handle, offset, data` | handle-based write; `offset` ignored in mode `a` |

The path-based `read`/`write` (with `path` instead of `handle`) remain as short
one-shot operations for compatibility.

Error codes: `not_found`, `exists`, `permission_denied`, `is_dir`, `not_dir`,
`os_error`, `unknown_op`, `auth_failed`, `locked`, `not_locked`, `bad_handle`,
`bad_mode`, `missing_dependency`, `version_mismatch`.

## Open semantics

- `open(path, "w")` truncates (or creates) the file and takes an **exclusive lock**
  on the path for this connection. Fails with `locked` if another client holds it.
- `open(path, "a")` creates if missing, appends on every write, same exclusive lock.
There are two kinds of read snapshots:

1. **Open-time snapshot** (via `open(path, "r")`): taken only when nobody has the
   file open for writing. If the path is currently write-locked, the reader
   instead receives the **lock-time snapshot** — the content captured
   prophylactically when the lock was acquired, before any of the writer's
   changes. Otherwise an immediate snapshot of the current content (one atomic
   `pread`). `open(path, "r")` never waits.
2. **Stat-time snapshot** (via `stat(path)`): for clients that understand mutable
   files. Every `stat(path)` issued by the same connection advances the snapshot
   of its open `r`-handles on that path to the **latest** content, even while a
   writer holds the lock. When the file is not write-locked, stat and content are
   read atomically under the per-path guard, so the returned `size`/`mtime_ns` are
   consistent with the snapshot. `stat` never blocks on a write lock.
- `open(path, "r", live=true)` never waits for locks and takes no snapshot: every
  `read(handle, offset, size)` reads the current file content at read time (atomic
  per call via pread). This is the mode for `tail -f`-style following of a file
  that another client appends to via mode `a`. Content may change between two
  reads of the same handle.
- The lock is released by `close(handle)` or when the connection drops.

## Lock-time snapshots (open-time snapshot while locked)

Whenever an exclusive lock is acquired (`open(path, "w"/"a")` or `lock`), the server
captures a prophylactic snapshot of the content as it was at lock time and stores
it on the path. Readers that `open(path, "r")` while the lock is held get exactly
that snapshot, so they always see a consistent pre-write state — never a
half-written file. The snapshot is discarded when the lock is released.

## Concurrency

The server handles each connection on its own thread. Mutating operations
(write/create/truncate/mkdir/unlink/rmdir/rename/chmod/utimens/symlink and one-shot
path-based read/write) are serialized per resolved path, so concurrent clients
never interleave a single call on the same file. The exclusive lock taken by
`open(path, "w"/"a")` or `lock` is a *write* lock: while it is held, mutating
operations on that path block, but metadata reads (`stat`, `list`, `readlink`)
and live reads (`open(path, "r", live=true)`) always return the current state
immediately — the file on the server is already updated, even before the writer
closes its handle. This is what makes `tail -f` work while another client appends.

Requests on one connection are answered strictly in order. Clients should use one
connection per thread or serialize access with a lock.
