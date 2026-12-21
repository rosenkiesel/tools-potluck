import base64
import importlib
import importlib.metadata
import json
import socket
import struct
from collections import namedtuple

PROTOCOL_VERSION = 1
MAX_MESSAGE_SIZE = 64 * 1024 * 1024
_HEADER = struct.Struct(">I")


class ProtocolError(Exception):
    pass


class RemoteError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def encode_data(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def decode_data(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def send_message(sock, obj: dict) -> None:
    payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_MESSAGE_SIZE:
        raise ProtocolError("outgoing message too large")
    sock.sendall(_HEADER.pack(len(payload)) + payload)


def _recv_exact(sock, n: int) -> bytes:
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("connection closed by peer")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_message(sock) -> dict:
    (length,) = _HEADER.unpack(_recv_exact(sock, _HEADER.size))
    if length > MAX_MESSAGE_SIZE:
        raise ProtocolError("incoming message too large")
    return json.loads(_recv_exact(sock, length).decode("utf-8"))


def make_request(op: str, **fields) -> dict:
    return {"v": PROTOCOL_VERSION, "op": op, **fields}


def make_ok(**fields) -> dict:
    return {"ok": True, **fields}


def make_error(code: str, message: str) -> dict:
    return {"ok": False, "code": code, "message": message}


def missing_dependency_message(dependency: str, host: str | None = None) -> str:
    return f"missing dependency {dependency} on host {host or socket.gethostname()}"


ImportResult = namedtuple("ImportResult", ["module", "version"])


def careful_import(pkg: str) -> dict:
    try:
        mod = importlib.import_module(pkg)
    except Exception:
        return {pkg: ImportResult(None, None)}
    try:
        version = importlib.metadata.version(pkg)
    except importlib.metadata.PackageNotFoundError:
        version = getattr(mod, "__version__", None)
    return {pkg: ImportResult(mod, version)}


STATUS_PACKAGES = ("remotefs", "pyfuse3")


def dependency_status(packages=STATUS_PACKAGES) -> dict:
    status = {}
    for pkg in packages:
        status.update(**careful_import(pkg))
    return {pkg: {"available": r.module is not None, "version": r.version} for pkg, r in status.items()}


def deps_mismatch(local: dict, remote: dict) -> str | None:
    for pkg in STATUS_PACKAGES:
        if pkg == "pyfuse3":
            continue
        a = (local.get(pkg) or {}).get("version")
        b = (remote.get(pkg) or {}).get("version")
        if a and b and a.split(".")[0] != b.split(".")[0]:
            return f"{pkg} major version differs: local {a} vs remote {b}"
    return None
