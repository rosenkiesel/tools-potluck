import shlex
import subprocess
import time


class Tunnel:
    def __init__(self, ssh_target: str, remote_port: int, local_port: int, extra_args: list[str] | None = None):
        self.ssh_target = ssh_target
        self.remote_port = remote_port
        self.local_port = local_port
        self.extra_args = extra_args or []
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        cmd = [
            "ssh", "-N",
            "-L", f"127.0.0.1:{self.local_port}:127.0.0.1:{self.remote_port}",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            *self.extra_args,
            self.ssh_target,
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        if self._proc.poll() is not None:
            raise RuntimeError(f"ssh tunnel exited immediately with code {self._proc.returncode}: {' '.join(shlex.quote(c) for c in cmd)}")

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
