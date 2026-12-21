import socket
import threading

from . import protocol


class RemoteFSClient:
    def __init__(self, host: str, port: int, token: str | None = None, timeout: float = 30.0):
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None

    def connect(self) -> None:
        with self._lock:
            self._close_locked()
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            protocol.send_message(sock, {
                "v": protocol.PROTOCOL_VERSION, "op": "hello", "token": self.token,
                "deps": protocol.dependency_status(),
            })
            resp = protocol.recv_message(sock)
            if not resp.get("ok"):
                sock.close()
                raise protocol.RemoteError(resp.get("code", "auth_failed"), resp.get("message", "authentication failed"))
            mismatch = protocol.deps_mismatch(protocol.dependency_status(), resp.get("deps") or {})
            if mismatch:
                sock.close()
                raise protocol.RemoteError("version_mismatch", mismatch)
            self._sock = sock

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def call(self, op: str, **fields) -> dict:
        with self._lock:
            for attempt in (0, 1):
                if self._sock is None:
                    self.connect()
                try:
                    protocol.send_message(self._sock, protocol.make_request(op, **fields))
                    resp = protocol.recv_message(self._sock)
                except (ConnectionError, OSError):
                    self._close_locked()
                    if attempt == 1:
                        raise
                    continue
                if not resp.get("ok"):
                    raise protocol.RemoteError(resp.get("code", "error"), resp.get("message", "unknown error"))
                return resp

    def ping(self) -> bool:
        return bool(self.call("ping").get("pong"))

    def lock(self, path: str, owner: str, timeout: float = 10.0) -> None:
        self.call("lock", path=path, owner=owner, timeout=timeout)

    def unlock(self, path: str, owner: str) -> None:
        self.call("unlock", path=path, owner=owner)

    def open(self, path: str, mode: str = "r", timeout: float = 10.0, mode_bits: int = 0o644, live: bool = False) -> int:
        resp = self.call("open", path=path, mode=mode, timeout=timeout, mode_bits=mode_bits, live=live)
        return int(resp["handle"])

    def close_handle(self, handle: int) -> None:
        self.call("close", handle=handle)

    def read_handle(self, handle: int, offset: int, size: int) -> bytes:
        resp = self.call("read", handle=handle, offset=offset, size=size)
        return protocol.decode_data(resp["data"])

    def write_handle(self, handle: int, offset: int, data: bytes) -> int:
        resp = self.call("write", handle=handle, offset=offset, data=protocol.encode_data(data))
        return int(resp["size"])

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()
