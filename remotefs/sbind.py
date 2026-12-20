import argparse
import secrets
import subprocess
import sys
import time

from .client import RemoteFSClient
from . import server as server_mod
from .tunnel import Tunnel

DEFAULT_PORT = 2222


def parse_endpoint(spec: str):
    if ":" in spec:
        head, path = spec.split(":", 1)
        if head and "/" not in head:
            return ("remote", head, path or ".")
    return ("local", None, spec)


def ensure_remote_server(host: str, root: str, port: int, token: str) -> None:
    probe = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=5", host,
         f"python3 -c \"import socket;socket.create_connection(('127.0.0.1',{port}),2).close()\""],
        capture_output=True,
    )
    if probe.returncode == 0:
        return
    cmd = (
        f"nohup python3 -m remotefs.server --root {root} --port {port} --token {token} "
        f">/dev/null 2>&1 &"
    )
    subprocess.run(["ssh", host, cmd], check=True)
    time.sleep(1.0)


def mount_local(remote_host: str, remote_path: str, mountpoint: str, port: int, token: str, live_reads: bool) -> None:
    from . import fuse_fs
    ensure_remote_server(remote_host, remote_path, port, token)
    argv = [mountpoint, "--ssh", remote_host, "--port", str(port), "--token", token]
    if live_reads:
        argv.append("--live-reads")
    fuse_fs.main(argv)


def mount_remote(local_path: str, remote_host: str, remote_path: str, port: int, token: str, live_reads: bool) -> None:
    srv = server_mod.make_server(local_path, "127.0.0.1", port, token)
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    tunnel = Tunnel(remote_host, remote_port=port, local_port=port, extra_args=["-R"])
    tunnel.start()
    flag = " --live-reads" if live_reads else ""
    cmd = f"python3 -m remotefs.fuse_fs {remote_path} --port {port} --token {token}{flag}"
    proc = subprocess.Popen(["ssh", remote_host, cmd])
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
