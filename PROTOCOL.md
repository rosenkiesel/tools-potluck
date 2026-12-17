# remotefs wire protocol v1

Transport: TCP. Every message is a 4-byte big-endian unsigned length header followed by
that many bytes of UTF-8 JSON. Maximum message size: 64 MiB.

All requests carry `"v": 1` and an `"op"` name. All responses carry `"ok": true` plus
result fields, or `"ok": false` with `"code"` and `"message"`.

Binary payloads (`data`) are base64-encoded. Paths are UTF-8 strings relative to the
server root, always starting with `/`. Timestamps are integer nanoseconds.

## Handshake

If the server was started with a token, the client must send first:

```json
{"v": 1, "op": "hello", "token": "<secret>"}
```

Server replies `{"ok": true}` or `{"ok": false, "code": "auth_failed", ...}` and closes.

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
| `open` | `path, mode` (`r`/`w`/`a`), `timeout`, `mode_bits` | returns `handle`, `size` |
| `close` | `handle` | closes the handle and releases its lock |
| `read` | `handle, offset, size` | handle-based read (see semantics below) |
| `write` | `handle, offset, data` | handle-based write; `offset` ignored in mode `a` |

The path-based `read`/`write` (with `path` instead of `handle`) remain as short
one-shot operations for compatibility.

Error codes: `not_found`, `exists`, `permission_denied`, `is_dir`, `not_dir`,
`os_error`, `unknown_op`, `auth_failed`, `locked`, `not_locked`, `bad_handle`, `bad_mode`.

## Open semantics

- `open(path, "w")` truncates (or creates) the file and takes an **exclusive lock**
  on the path for this connection. Fails with `locked` if another client holds it.
- `open(path, "a")` creates if missing, appends on every write, same exclusive lock.
- `open(path, "r")` on an **unlocked** file reads the whole content once at open
  time and serves all later reads from that immutable snapshot — later writers do
  not affect an already-open reader. If the file is locked by another client, the
  open waits up to `timeout` seconds for release, then snapshots.
- The lock is released by `close(handle)` or when the connection drops.

## Concurrency

The server handles each connection on its own thread. All file operations are
serialized per resolved path, so concurrent clients never interleave a single
read/write/mkdir/... call on the same file. On top of that, `open` for writing and
`lock`/`unlock` provide cooperative exclusive access: while an owner holds the lock,
all other operations on that path block until the lock is released or their wait
times out.

Requests on one connection are answered strictly in order. Clients should use one
connection per thread or serialize access with a lock.
