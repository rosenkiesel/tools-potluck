import argparse
import hashlib
import os
import secrets
import subprocess
import sys

from . import server as server_mod
from .tunnel import Tunnel

DEFAULT_PORT = 2222
REMOTE_BASE = "~/.cache/sbind"


def parse_endpoint(spec: str):
    if ":" in spec:
        head, path = spec.split(":", 1)
        if head and "/" not in head:
            return ("remote", head, path or ".")
    return ("local", None, spec)


def package_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def package_hash() -> str:
    h = hashlib.sha256()
    for name in sorted(os.listdir(package_dir())):
        if name.endswith(".py"):
            with open(os.path.join(package_dir(), name), "rb") as f:
                h.update(name.encode())
                h.update(f.read())
    return h.hexdigest()[:16]


def remote_pkg_dir() -> str:
    return f"{REMOTE_BASE}/{package_hash()}/pkg"


def remote_shell_command(rdir: str, inner: str) -> str:
    return f"mkdir -p {rdir} && tar -xzf - -C {rdir} && {inner}"


def stream_package(host: str, cmd: str, foreground: bool = False):
    tar = subprocess.Popen(
        ["tar", "-czf", "-", "-C", os.path.dirname(package_dir()), "remotefs"],
        stdout=subprocess.PIPE,
    )
    proc = subprocess.Popen(["ssh", host, cmd], stdin=tar.stdout)
    tar.stdout.close()
    if foreground:
        return proc, tar
    rc = proc.wait()
    tar.wait()
    if rc != 0 or tar.returncode != 0:
        raise RuntimeError(f"streaming remotefs package to {host} failed (ssh rc={rc}, tar rc={tar.returncode})")
    return None, None


def ensure_remote_server(host: str, root: str, port: int, token: str) -> None:
    rdir = remote_pkg_dir()
    probe = f"python3 -c \"import socket;socket.create_connection(('127.0.0.1',{port}),2).close()\""
    start = (
        f"cd {rdir} && PYTHONPATH={rdir} nohup python3 -m remotefs.server "
        f"--root {root} --port {port} --token {token} >/dev/null 2>&1 &"
    )
    inner = f"{{ {probe} 2>/dev/null || {start}; sleep 1; }}"
    stream_package(host, remote_shell_command(rdir, inner))


def mount_local(remote_host: str, remote_path: str, mountpoint: str, port: int, token: str, live_reads: bool) -> None:
    from . import fuse_fs
    ensure_remote_server(remote_host, remote_path, port, token)
    argv = [mountpoint, "--ssh", remote_host, "--port", str(port), "--token", token]
    if live_reads:
        argv.append("--live-reads")
    fuse_fs.main(argv)


def mount_remote(local_path: str, remote_host: str, remote_path: str, port: int, token: str, live_reads: bool) -> None:
    probe = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=5", remote_host, "python3 -c 'import pyfuse3'"],
        capture_output=True,
    )
    if probe.returncode != 0:
        sys.exit(
            f"error: {remote_host} runs the FUSE mount in this direction and needs pyfuse3 + libfuse:\n"
            f"  ssh {remote_host} 'pip install pyfuse3'   # plus system package libfuse3/fuse3"
        )
    rdir = remote_pkg_dir()
    srv = server_mod.make_server(local_path, "127.0.0.1", port, token)
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    tunnel = Tunnel(remote_host, remote_port=port, local_port=port, extra_args=["-R"])
    tunnel.start()
    flag = " --live-reads" if live_reads else ""
    inner = f"cd {rdir} && PYTHONPATH={rdir} python3 -m remotefs.fuse_fs {remote_path} --port {port} --token {token}{flag}"
    proc, tar = stream_package(remote_host, remote_shell_command(rdir, inner), foreground=True)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
    finally:
        tunnel.stop()
        srv.shutdown()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="sbind",
        description="Bind-mount a directory over SSH, scp-style paths: sbind foo@baz:~/dir local OR sbind local foo@baz:~/dir",
    )
    parser.add_argument("src")
    parser.add_argument("dst")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--live-reads", action="store_true", help="read files live (tail -f) instead of snapshots")
    args = parser.parse_args(argv)

    src_kind, src_host, src_path = parse_endpoint(args.src)
    dst_kind, dst_host, dst_path = parse_endpoint(args.dst)
    if src_kind == dst_kind:
        parser.error("exactly one side must be remote, e.g. sbind foo@baz:~/dir /mnt/point")
    token = secrets.token_hex(16)
    if src_kind == "remote":
        mount_local(src_host, src_path, dst_path, args.port, token, args.live_reads)
    else:
        mount_remote(src_path, dst_host, dst_path, args.port, token, args.live_reads)


if __name__ == "__main__":
    main()
