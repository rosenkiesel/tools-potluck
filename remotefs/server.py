import argparse
import contextlib
import os
import socket
import socketserver
import stat as statmod
import threading
import time
import uuid

from . import protocol


def _stat_to_dict(st: os.stat_result) -> dict:
    return {
        "mode": st.st_mode,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "atime_ns": st.st_atime_ns,
        "ctime_ns": st.st_ctime_ns,
        "nlink": st.st_nlink,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "rdev": st.st_rdev,
        "ino": st.st_ino,
        "is_dir": statmod.S_ISDIR(st.st_mode),
        "is_symlink": statmod.S_ISLNK(st.st_mode),
    }


class LockedError(Exception):
    pass


class PathGuard:
    def __init__(self):
        self._cond = threading.Condition()
        self._exclusive_owner: str | None = None
        self._lock_snapshot: bytes | None = None
        self._short_count = 0

    @contextlib.contextmanager
    def short(self):
        with self._cond:
            while self._exclusive_owner is not None:
                self._cond.wait()
            self._short_count += 1
        try:
            yield
        finally:
            with self._cond:
                self._short_count -= 1
                if self._short_count == 0:
                    self._cond.notify_all()

    def acquire_short(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._exclusive_owner is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self._short_count += 1
            return True

    def release_short(self) -> None:
        with self._cond:
            self._short_count -= 1
            if self._short_count == 0:
                self._cond.notify_all()

    def acquire_exclusive(self, owner: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._exclusive_owner is not None or self._short_count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self._exclusive_owner = owner
            return True

    def set_lock_snapshot(self, data: bytes) -> None:
        with self._cond:
            self._lock_snapshot = data

    def get_lock_snapshot(self) -> bytes | None:
        with self._cond:
            return self._lock_snapshot

    def is_exclusively_locked(self) -> bool:
        with self._cond:
            return self._exclusive_owner is not None

    def release_exclusive(self, owner: str) -> bool:
        with self._cond:
            if self._exclusive_owner != owner:
                return False
            self._exclusive_owner = None
            self._lock_snapshot = None
            self._cond.notify_all()
            return True


class OpenHandle:
    def __init__(self, handle_id: int, full_path: str, mode: str, live: bool = False):
        self.id = handle_id
        self.full_path = full_path
        self.mode = mode
        self.live = live
        self.snapshot: bytes | None = None
        self.fd: int | None = None
        self.lock_guard: PathGuard | None = None
        self.lock_owner: str | None = None

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class ConnectionState:
    def __init__(self):
        self.owner = uuid.uuid4().hex
        self.handles: dict[int, OpenHandle] = {}
        self._next_handle = 1
        self._guard = threading.Lock()

    def new_handle(self, full_path: str, mode: str, live: bool = False) -> OpenHandle:
        with self._guard:
            h = OpenHandle(self._next_handle, full_path, mode, live)
            self._next_handle += 1
            self.handles[h.id] = h
            return h

    def get_handle(self, handle_id) -> OpenHandle | None:
        with self._guard:
            return self.handles.get(int(handle_id))

    def snapshot_handles_for(self, full_path: str) -> list:
        with self._guard:
            return [h for h in self.handles.values() if h.mode == "r" and not h.live and h.full_path == full_path]

    def drop_handle(self, handle_id: int) -> OpenHandle | None:
        with self._guard:
            return self.handles.pop(int(handle_id), None)


class DirectoryService:
    def __init__(self, root: str, token: str | None = None):
        self.root = os.path.realpath(root)
        self.token = token
        self._guards_guard = threading.Lock()
        self._guards: dict[str, PathGuard] = {}

    def resolve(self, path: str) -> str:
        if not isinstance(path, str):
            raise PermissionError("invalid path")
        candidate = os.path.realpath(os.path.join(self.root, path.lstrip("/")))
        if candidate != self.root and not candidate.startswith(self.root + os.sep):
            raise PermissionError("path escapes root directory")
        return candidate

    def _guard(self, full_path: str) -> PathGuard:
        with self._guards_guard:
            guard = self._guards.get(full_path)
            if guard is None:
                guard = PathGuard()
                self._guards[full_path] = guard
            return guard

    @staticmethod
    def _snapshot_file(full: str) -> bytes:
        try:
            fd = os.open(full, os.O_RDONLY)
        except FileNotFoundError:
            return b""
        try:
            size = os.fstat(fd).st_size
            return os.pread(fd, size, 0) if size else b""
        finally:
            os.close(fd)

    def handle(self, req: dict, state: ConnectionState) -> dict:
        op = req.get("op")
        try:
            if op == "ping":
                return protocol.make_ok(pong=True)
            if op == "lock":
                full = self.resolve(req["path"])
                owner = str(req.get("owner", ""))
                timeout = float(req.get("timeout", 10.0))
                guard = self._guard(full)
                if guard.acquire_exclusive(owner, timeout):
                    guard.set_lock_snapshot(self._snapshot_file(full))
                    return protocol.make_ok()
                return protocol.make_error("locked", "path is locked by another owner")
            if op == "unlock":
                full = self.resolve(req["path"])
                owner = str(req.get("owner", ""))
                if self._guard(full).release_exclusive(owner):
                    return protocol.make_ok()
                return protocol.make_error("not_locked", "path is not locked by this owner")
            if op == "open":
                return self._open(req, state)
            if op == "close":
                return self._close(req, state)
            if "handle" in req and op in ("read", "write"):
                return self._handle_io(op, req, state)
            path_key = req.get("path") or req.get("src")
            full = self.resolve(path_key) if isinstance(path_key, str) else self.root
            if op == "stat":
                return protocol.make_ok(**self._stat_and_refresh(req, state, full))
            if op in ("list", "readlink"):
                return self._handle_op(op, req, full)
            with self._guard(full).short():
                return self._handle_op(op, req, full)
        except LockedError as e:
            return protocol.make_error("locked", str(e))
        except KeyError as e:
            return protocol.make_error("bad_handle", f"unknown handle: {e}")
        except PermissionError as e:
            return protocol.make_error("permission_denied", str(e))
        except FileNotFoundError:
            return protocol.make_error("not_found", "no such file or directory")
        except FileExistsError:
            return protocol.make_error("exists", "file exists")
        except IsADirectoryError:
            return protocol.make_error("is_dir", "is a directory")
        except NotADirectoryError:
            return protocol.make_error("not_dir", "not a directory")
        except OSError as e:
            return protocol.make_error("os_error", e.strerror or str(e))

    def _stat_and_refresh(self, req: dict, state: ConnectionState, full: str) -> dict:
        guard = self._guard(full)
        got = guard.acquire_short(float(req.get("timeout", 0.0)))
        try:
            st = _stat_to_dict(os.stat(full))
            if got:
                fd = os.open(full, os.O_RDONLY)
                try:
                    size = os.fstat(fd).st_size
                    data = os.pread(fd, size, 0) if size else b""
                finally:
                    os.close(fd)
                for h in state.snapshot_handles_for(full):
                    h.snapshot = data
            return st
        finally:
            if got:
                guard.release_short()

    def _open(self, req: dict, state: ConnectionState) -> dict:
        mode = req.get("mode", "r")
        if mode not in ("r", "w", "a"):
            return protocol.make_error("bad_mode", f"unsupported mode: {mode!r}")
        timeout = float(req.get("timeout", 10.0))
        full = self.resolve(req["path"])
        guard = self._guard(full)
        if mode == "r":
            if req.get("live"):
                fd = os.open(full, os.O_RDONLY)
                h = state.new_handle(full, mode, live=True)
                h.fd = fd
                return protocol.make_ok(handle=h.id, size=os.fstat(fd).st_size)
            got = guard.acquire_short(0.0)
            try:
                locked_snapshot = guard.get_lock_snapshot() if guard.is_exclusively_locked() else None
                if locked_snapshot is not None:
                    snapshot = locked_snapshot
                else:
                    fd = os.open(full, os.O_RDONLY)
                    try:
                        size = os.fstat(fd).st_size
                        snapshot = os.pread(fd, size, 0) if size else b""
                    finally:
                        os.close(fd)
            finally:
                if got:
                    guard.release_short()
            h = state.new_handle(full, mode)
            h.snapshot = snapshot
            return protocol.make_ok(handle=h.id, size=len(snapshot))
        owner = f"{state.owner}:open"
        if not guard.acquire_exclusive(owner, timeout):
            raise LockedError("path is locked by another owner")
        guard.set_lock_snapshot(self._snapshot_file(full))
        h = state.new_handle(full, mode)
        try:
            if mode == "w":
                h.fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, int(req.get("mode_bits", 0o644)))
            else:
                h.fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_APPEND, int(req.get("mode_bits", 0o644)))
        except Exception:
            guard.release_exclusive(owner)
            state.drop_handle(h.id)
            raise
        h.lock_owner = owner
        h.lock_guard = guard
        st = os.fstat(h.fd)
        return protocol.make_ok(handle=h.id, size=st.st_size)

    def _close(self, req: dict, state: ConnectionState) -> dict:
        h = state.get_handle(req.get("handle"))
        if h is None:
            return protocol.make_error("bad_handle", "unknown handle")
        state.drop_handle(h.id)
        h.close()
        if h.lock_guard is not None and h.lock_owner is not None:
            h.lock_guard.release_exclusive(h.lock_owner)
        return protocol.make_ok()

    def _handle_io(self, op: str, req: dict, state: ConnectionState) -> dict:
        h = state.get_handle(req.get("handle"))
        if h is None:
            raise KeyError(req.get("handle"))
        if op == "read":
            if h.mode != "r" or h.snapshot is None:
                if h.fd is None:
                    raise KeyError(req.get("handle"))
                data = os.pread(h.fd, int(req["size"]), int(req["offset"]))
            else:
                off, size = int(req["offset"]), int(req["size"])
                data = h.snapshot[off:off + size]
            return protocol.make_ok(data=protocol.encode_data(data), size=len(data))
        if h.fd is None:
            raise KeyError(req.get("handle"))
        data = protocol.decode_data(req["data"])
        if h.mode == "a":
            written = os.write(h.fd, data)
        else:
            written = os.pwrite(h.fd, data, int(req["offset"]))
        return protocol.make_ok(size=written)

    def _handle_op(self, op: str, req: dict, full: str) -> dict:
        if op == "stat":
            return protocol.make_ok(**_stat_to_dict(os.stat(full)))
        if op == "list":
            return protocol.make_ok(entries=sorted(os.listdir(full)))
        if op == "read":
            fd = os.open(full, os.O_RDONLY)
            try:
                data = os.pread(fd, int(req["size"]), int(req["offset"]))
            finally:
                os.close(fd)
            return protocol.make_ok(data=protocol.encode_data(data), size=len(data))
        if op == "write":
            fd = os.open(full, os.O_WRONLY)
            try:
                written = os.pwrite(fd, protocol.decode_data(req["data"]), int(req["offset"]))
            finally:
                os.close(fd)
            return protocol.make_ok(size=written)
        if op == "create":
            fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_EXCL, int(req.get("mode", 0o644)))
            os.close(fd)
            return protocol.make_ok()
        if op == "truncate":
            with open(full, "r+b") as f:
                f.truncate(int(req["length"]))
            return protocol.make_ok()
        if op == "mkdir":
            os.mkdir(full, int(req.get("mode", 0o755)))
            return protocol.make_ok()
        if op == "unlink":
            os.unlink(full)
            return protocol.make_ok()
        if op == "rmdir":
            os.rmdir(full)
            return protocol.make_ok()
        if op == "rename":
            os.rename(full, self.resolve(req["dst"]))
            return protocol.make_ok()
        if op == "chmod":
            os.chmod(full, int(req["mode"]))
            return protocol.make_ok()
        if op == "utimens":
            ns = req.get("atime_ns"), req.get("mtime_ns")
            os.utime(full, ns=ns)
            return protocol.make_ok()
        if op == "readlink":
            return protocol.make_ok(target=os.readlink(full))
        if op == "symlink":
            os.symlink(req["target"], full)
            return protocol.make_ok()
        return protocol.make_error("unknown_op", f"unsupported op: {op!r}")


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        service: DirectoryService = self.server.service
        state = ConnectionState()
        if service.token is not None:
            try:
                hello = protocol.recv_message(self.request)
            except (ConnectionError, protocol.ProtocolError):
                return
            if hello.get("op") != "hello" or hello.get("token") != service.token:
                protocol.send_message(self.request, protocol.make_error("auth_failed", "invalid token"))
                return
            protocol.send_message(self.request, protocol.make_ok())
        try:
            while True:
                try:
                    req = protocol.recv_message(self.request)
                except (ConnectionError, protocol.ProtocolError):
                    break
                protocol.send_message(self.request, service.handle(req, state))
        finally:
            for h in list(state.handles.values()):
                h.close()
                if h.lock_guard is not None and h.lock_owner is not None:
                    h.lock_guard.release_exclusive(h.lock_owner)


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


def make_server(root: str, host: str, port: int, token: str | None = None) -> ThreadingTCPServer:
    server = ThreadingTCPServer((host, port), _Handler)
    server.service = DirectoryService(root, token)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="remotefs directory server")
    parser.add_argument("--root", required=True, help="directory to expose")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2222)
    parser.add_argument("--token", default=None, help="shared secret required by clients")
    args = parser.parse_args(argv)

    server = make_server(args.root, args.host, args.port, args.token)
    print(f"serving {os.path.realpath(args.root)} on {args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
