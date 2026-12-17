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
            if self.token is not None:
                protocol.send_message(sock, {"v": protocol.PROTOCOL_VERSION, "op": "hello", "token": self.token})
                resp = protocol.recv_message(sock)
                if not resp.get("ok"):
                    sock.close()
                    raise protocol.RemoteError(resp.get("code", "auth_failed"), resp.get("message", "authentication failed"))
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

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()
