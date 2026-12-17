import argparse
import contextlib
import os
import socket
import socketserver
import stat as statmod
import threading
import time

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


class PathGuard:
    def __init__(self):
        self._cond = threading.Condition()
        self._exclusive_owner: str | None = None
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

    def release_exclusive(self, owner: str) -> bool:
        with self._cond:
            if self._exclusive_owner != owner:
                return False
            self._exclusive_owner = None
            self._cond.notify_all()
            return True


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

    def handle(self, req: dict) -> dict:
        op = req.get("op")
        try:
            if op == "lock":
                full = self.resolve(req["path"])
                owner = str(req.get("owner", ""))
                timeout = float(req.get("timeout", 10.0))
                if self._guard(full).acquire_exclusive(owner, timeout):
                    return protocol.make_ok()
                return protocol.make_error("locked", "path is locked by another owner")
            if op == "unlock":
                full = self.resolve(req["path"])
                owner = str(req.get("owner", ""))
                if self._guard(full).release_exclusive(owner):
                    return protocol.make_ok()
                return protocol.make_error("not_locked", "path is not locked by this owner")
            if op == "ping":
                return protocol.make_ok(pong=True)
            path_key = req.get("path") or req.get("src")
            full = self.resolve(path_key) if isinstance(path_key, str) else self.root
            with self._guard(full).short():
                return self._handle_op(op, req, full)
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
        if service.token is not None:
            try:
                hello = protocol.recv_message(self.request)
            except (ConnectionError, protocol.ProtocolError):
                return
            if hello.get("op") != "hello" or hello.get("token") != service.token:
                protocol.send_message(self.request, protocol.make_error("auth_failed", "invalid token"))
                return
            protocol.send_message(self.request, protocol.make_ok())
        while True:
            try:
                req = protocol.recv_message(self.request)
            except (ConnectionError, protocol.ProtocolError):
                return
            protocol.send_message(self.request, service.handle(req))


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
