from __future__ import annotations

from .client import RemoteFSClient
from . import protocol
from .protocol import careful_import
from .tunnel import Tunnel

argparse, _ = careful_import("argparse")
asyncio, _ = careful_import("asyncio")
errno, _ = careful_import("errno")
os, _ = careful_import("os")
statmod, _ = careful_import("stat")
sys, _ = careful_import("sys")
pyfuse3, pyfuse3_version = careful_import("pyfuse3")

ROOT_INODE = 1


def _err(code: str) -> int:
    return {
        "not_found": -errno.ENOENT,
        "exists": -errno.EEXIST,
        "permission_denied": -errno.EACCES,
        "is_dir": -errno.EISDIR,
        "not_dir": -errno.ENOTDIR,
    }.get(code, -errno.EIO)


class RemoteFS(pyfuse3.Operations if pyfuse3 is not None else object):
    def __init__(self, client: RemoteFSClient, live_reads: bool = False):
        super().__init__()
        self.client = client
        self.live_reads = live_reads
        self._ino_lock = asyncio.Lock()
        self._ino_by_path: dict[str, int] = {"/": ROOT_INODE}
        self._path_by_ino: dict[int, str] = {ROOT_INODE: "/"}
        self._next_ino = ROOT_INODE + 1

    async def _call(self, op: str, **fields) -> dict:
        return await asyncio.to_thread(self.client.call, op, **fields)

    async def _ino_for(self, path: str) -> int:
        async with self._ino_lock:
            if path in self._ino_by_path:
                return self._ino_by_path[path]
            ino = self._next_ino
            self._next_ino += 1
            self._ino_by_path[path] = ino
            self._path_by_ino[ino] = path
            return ino

    def _path(self, inode: int) -> str:
        return self._path_by_ino.get(inode, "/")

    def _entry(self, path: str, st: dict) -> pyfuse3.EntryAttributes:
        ino = self._ino_for(path) if asyncio.get_event_loop().is_running() else None
        attr = pyfuse3.EntryAttributes()
        attr.st_mode = int(st["mode"])
        attr.st_size = int(st["size"])
        attr.st_mtime_ns = int(st["mtime_ns"])
        attr.st_atime_ns = int(st["atime_ns"])
        attr.st_ctime_ns = int(st["ctime_ns"])
        attr.st_nlink = int(st["nlink"])
        attr.st_uid = int(st["uid"])
        attr.st_gid = int(st["gid"])
        attr.st_rdev = int(st["rdev"])
        attr.st_ino = int(st["ino"])
        attr.generation = 1
        attr.entry_timeout = 0
        attr.attr_timeout = 0
        return attr

    async def getattr(self, inode, ctx=None):
        path = self._path(inode)
        try:
            st = await self._call("stat", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        return self._entry(path, st)

    async def lookup(self, parent_inode, name, ctx=None):
        path = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        try:
            st = await self._call("stat", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        return self._entry(path, st)

    async def readdir(self, inode, off, token):
        path = self._path(inode)
        try:
            entries = await self._call("list", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        names = [".", ".."] + entries["entries"]
        for i, name in enumerate(names):
            if i < off:
                continue
            child = os.path.join(path, name) if name not in (".", "..") else path
            try:
                st = await self._call("stat", path=child)
                entry = self._entry(child, st)
            except protocol.RemoteError:
                entry = pyfuse3.EntryAttributes()
                entry.st_ino = await self._ino_for(child)
                entry.st_mode = statmod.S_IFREG | 0o644
            ok = pyfuse3.readdir_reply(token, i + 1, name, entry)
            if not ok:
                break

    def _mode_for_flags(self, flags: int) -> str:
        accmode = flags & os.O_ACCMODE
        if accmode == os.O_RDONLY:
            return "r"
        if flags & os.O_APPEND:
            return "a"
        return "w"

    async def open(self, inode, flags, ctx=None):
        path = self._path(inode)
        mode = self._mode_for_flags(flags)
        live = self.live_reads and mode == "r"
        try:
            resp = await asyncio.to_thread(self.client.open, path, mode, live=live)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        fi = pyfuse3.FileInfo()
        fi.fh = resp
        fi.keep_cache = False
        return fi

    async def release(self, fh):
        try:
            await asyncio.to_thread(self.client.close_handle, fh)
        except protocol.RemoteError:
            pass

    async def fsync(self, fh, datasync):
        return None

    async def read(self, fh, off, size):
        try:
            return await asyncio.to_thread(self.client.read_handle, fh, off, size)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def write(self, fh, off, data):
        try:
            return await asyncio.to_thread(self.client.write_handle, fh, off, bytes(data))
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def create(self, parent_inode, name, mode, flags, ctx=None):
        path = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        try:
            handle = await asyncio.to_thread(self.client.open, path, "w", 10.0, mode & 0o7777)
            st = await self._call("stat", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        fi = pyfuse3.FileInfo()
        fi.fh = handle
        return (fi, self._entry(path, st))

    async def mkdir(self, parent_inode, name, mode, ctx=None):
        path = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        try:
            await self._call("mkdir", path=path, mode=mode & 0o7777)
            st = await self._call("stat", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e
        return self._entry(path, st)

    async def unlink(self, parent_inode, name, ctx=None):
        path = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        try:
            await self._call("unlink", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def rmdir(self, parent_inode, name, ctx=None):
        path = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        try:
            await self._call("rmdir", path=path)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def rename(self, parent_inode, name, new_parent_inode, new_name, ctx=None):
        src = os.path.join(self._path(parent_inode), name.decode("utf-8", "surrogateescape"))
        dst = os.path.join(self._path(new_parent_inode), new_name.decode("utf-8", "surrogateescape"))
        try:
            await self._call("rename", src=src, dst=dst)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def truncate(self, inode, size, fh=None, ctx=None):
        path = self._path(inode)
        try:
            await self._call("truncate", path=path, length=size)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def chmod(self, inode, mode, ctx=None):
        path = self._path(inode)
        try:
            await self._call("chmod", path=path, mode=mode & 0o7777)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def utimens(self, inode, times, ctx=None):
        atime_ns, mtime_ns = times
        path = self._path(inode)
        try:
            await self._call("utimens", path=path, atime_ns=atime_ns, mtime_ns=mtime_ns)
        except protocol.RemoteError as e:
            raise OSError(_err(e.code)) from e

    async def statfs(self, inode, ctx=None):
        st = pyfuse3.StatvfsData()
        st.f_bsize = 4096
        st.f_frsize = 4096
        st.f_blocks = 1 << 40
        st.f_bfree = 1 << 40
        st.f_bavail = 1 << 40
        st.f_namemax = 255
        return st


def main(argv=None):
    parser = argparse.ArgumentParser(description="remotefs FUSE client")
    parser.add_argument("mountpoint")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2222)
    parser.add_argument("--token", default=None)
    parser.add_argument("--ssh", default=None, help="user@host to build an SSH tunnel through, e.g. -L via ssh -N -L")
    parser.add_argument("--local-port", type=int, default=2222, help="local tunnel port when --ssh is used")
    parser.add_argument("--live-reads", action="store_true", help="O_RDONLY opens read live content (for tail -f) instead of an immutable snapshot")
    args = parser.parse_args(argv)

    for mod in (argparse, asyncio, errno, os, statmod, sys, pyfuse3):
        if mod is None:
            raise SystemExit(protocol.missing_dependency_message("pyfuse3" if mod is pyfuse3 else "stdlib"))
    if pyfuse3 is None:
        raise SystemExit(protocol.missing_dependency_message("pyfuse3"))

    host, port = args.host, args.port
    tunnel = None
    if args.ssh:
        tunnel = Tunnel(args.ssh, remote_port=args.port, local_port=args.local_port)
        tunnel.start()
        host, port = "127.0.0.1", args.local_port

    client = RemoteFSClient(host, port, token=args.token)
    client.connect()
    if not client.ping():
        print("server did not answer ping", file=sys.stderr)
        sys.exit(1)

    fs = RemoteFS(client, live_reads=args.live_reads)
    try:
        pyfuse3.init(fs, args.mountpoint, [])
        asyncio.run(pyfuse3.main())
    finally:
        client.close()
        if tunnel:
            tunnel.stop()


if __name__ == "__main__":
    main()
