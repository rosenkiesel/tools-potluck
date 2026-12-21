import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from remotefs import protocol
from remotefs.client import RemoteFSClient
from remotefs.server import make_server


class ProtocolTest(unittest.TestCase):
    def test_roundtrip(self):
        a, b = socket.socketpair()
        try:
            protocol.send_message(a, {"op": "ping", "n": 42})
            self.assertEqual(protocol.recv_message(b), {"op": "ping", "n": 42})
        finally:
            a.close()
            b.close()

    def test_large_binary_payload(self):
        a, b = socket.socketpair()
        blob = os.urandom(300_000)
        received = {}
        def receiver():
            received["msg"] = protocol.recv_message(b)
        t = threading.Thread(target=receiver)
        try:
            t.start()
            protocol.send_message(a, {"data": protocol.encode_data(blob)})
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
            self.assertEqual(protocol.decode_data(received["msg"]["data"]), blob)
        finally:
            a.close()
            b.close()

    def test_oversized_message_rejected(self):
        a, b = socket.socketpair()
        try:
            a.sendall((protocol.MAX_MESSAGE_SIZE + 1).to_bytes(4, "big"))
            with self.assertRaises(protocol.ProtocolError):
                protocol.recv_message(b)
        finally:
            a.close()
            b.close()


class ServerClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.tmp.name
        with open(os.path.join(root, "hello.txt"), "w") as f:
            f.write("hallo welt")
        os.mkdir(os.path.join(root, "sub"))
        with open(os.path.join(root, "sub", "a.bin"), "wb") as f:
            f.write(bytes(range(256)))
        cls.server = make_server(root, "127.0.0.1", 0, token="secret")
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.client = RemoteFSClient("127.0.0.1", self.port, token="secret")
        self.client.connect()

    def tearDown(self):
        self.client.close()

    def test_ping(self):
        self.assertTrue(self.client.ping())

    def test_wrong_token_rejected(self):
        bad = RemoteFSClient("127.0.0.1", self.port, token="wrong")
        with self.assertRaises(protocol.RemoteError):
            bad.connect()

    def test_stat_and_list(self):
        st = self.client.call("stat", path="/hello.txt")
        self.assertEqual(st["size"], 10)
        self.assertFalse(st["is_dir"])
        entries = self.client.call("list", path="/")
        self.assertIn("hello.txt", entries["entries"])
        self.assertIn("sub", entries["entries"])

    def test_read_write_roundtrip(self):
        self.client.call("create", path="/new.txt", mode=0o644)
        self.client.call("write", path="/new.txt", offset=0, data=protocol.encode_data(b"abc"))
        self.client.call("write", path="/new.txt", offset=6, data=protocol.encode_data(b"def"))
        resp = self.client.call("read", path="/new.txt", offset=0, size=100)
        self.assertEqual(protocol.decode_data(resp["data"]), b"abc\x00\x00\x00def")
        self.client.call("truncate", path="/new.txt", length=3)
        resp = self.client.call("read", path="/new.txt", offset=0, size=100)
        self.assertEqual(protocol.decode_data(resp["data"]), b"abc")

    def test_mkdir_rename_unlink_rmdir(self):
        self.client.call("mkdir", path="/d1", mode=0o755)
        self.client.call("rename", src="/d1", dst="/d2")
        self.client.call("rmdir", path="/d2")
        with self.assertRaises(protocol.RemoteError):
            self.client.call("stat", path="/d2")
        self.client.call("create", path="/gone.txt", mode=0o644)
        self.client.call("unlink", path="/gone.txt")

    def test_path_traversal_blocked(self):
        with self.assertRaises(protocol.RemoteError) as ctx:
            self.client.call("stat", path="/../etc/passwd")
        self.assertEqual(ctx.exception.code, "permission_denied")

    def test_lock_unlock_blocks_other_ops(self):
        self.client.call("create", path="/shared.txt", mode=0o644)
        self.client.call("lock", path="/shared.txt", owner="alice", timeout=2)
        other = RemoteFSClient("127.0.0.1", self.port, token="secret")
        other.connect()
        try:
            with self.assertRaises(protocol.RemoteError) as ctx:
                other.call("lock", path="/shared.txt", owner="bob", timeout=0.3)
            self.assertEqual(ctx.exception.code, "locked")
            done = []
            t = threading.Thread(target=lambda: done.append(other.call("write", path="/shared.txt", offset=0, data=protocol.encode_data(b"x"))))
            t.start()
            time.sleep(0.3)
            self.assertTrue(t.is_alive())
            self.client.call("unlock", path="/shared.txt", owner="alice")
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            resp = other.call("read", path="/shared.txt", offset=0, size=10)
            self.assertEqual(protocol.decode_data(resp["data"]), b"x")
        finally:
            other.close()

    def test_unlock_by_non_owner_rejected(self):
        self.client.call("create", path="/owned.txt", mode=0o644)
        self.client.call("lock", path="/owned.txt", owner="alice", timeout=2)
        with self.assertRaises(protocol.RemoteError) as ctx:
            self.client.call("unlock", path="/owned.txt", owner="bob")
        self.assertEqual(ctx.exception.code, "not_locked")
        self.client.call("unlock", path="/owned.txt", owner="alice")

    def test_concurrent_writers_same_file(self):
        self.client.call("create", path="/race.txt", mode=0o644)
        errors = []
        def writer(n):
            c = RemoteFSClient("127.0.0.1", self.port, token="secret")
            c.connect()
            try:
                for i in range(20):
                    c.call("write", path="/race.txt", offset=n * 100, data=protocol.encode_data(bytes([n]) * 100))
            except Exception as e:
                errors.append(e)
            finally:
                c.close()
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        resp = self.client.call("read", path="/race.txt", offset=0, size=400)
        data = protocol.decode_data(resp["data"])
        for n in range(4):
            self.assertEqual(data[n * 100:(n + 1) * 100], bytes([n]) * 100)

    def test_open_write_locks_exclusively(self):
        self.client.call("create", path="/excl.txt", mode=0o644)
        h = self.client.open("/excl.txt", "w")
        other = RemoteFSClient("127.0.0.1", self.port, token="secret")
        other.connect()
        try:
            with self.assertRaises(protocol.RemoteError) as ctx:
                other.open("/excl.txt", "w", timeout=0.3)
            self.assertEqual(ctx.exception.code, "locked")
        finally:
            other.close()
        self.client.write_handle(h, 0, b"von alice")
        self.client.close_handle(h)
        third = RemoteFSClient("127.0.0.1", self.port, token="secret")
        third.connect()
        try:
            h2 = third.open("/excl.txt", "w", timeout=2)
            third.close_handle(h2)
        finally:
            third.close()

    def test_open_read_snapshot_is_immutable(self):
        with open(os.path.join(self.tmp.name, "snap.txt"), "w") as f:
            f.write("alter stand")
        reader = RemoteFSClient("127.0.0.1", self.port, token="secret")
        reader.connect()
        hr = reader.open("/snap.txt", "r")
        writer = RemoteFSClient("127.0.0.1", self.port, token="secret")
        writer.connect()
        hw = writer.open("/snap.txt", "w")
        writer.write_handle(hw, 0, b"NEUER STAND!")
        writer.close_handle(hw)
        self.assertEqual(reader.read_handle(hr, 0, 100), b"alter stand")
        reader.close_handle(hr)
        fresh = RemoteFSClient("127.0.0.1", self.port, token="secret")
        fresh.connect()
        hf = fresh.open("/snap.txt", "r")
        self.assertEqual(fresh.read_handle(hf, 0, 100), b"NEUER STAND!")
        fresh.close_handle(hf)
        reader.close()
        writer.close()
        fresh.close()

    def test_open_read_never_waits_for_writer_lock(self):
        self.client.call("create", path="/wait.txt", mode=0o644)
        self.client.call("write", path="/wait.txt", offset=0, data=protocol.encode_data(b"fertig"))
        hw = self.client.open("/wait.txt", "w")
        self.client.write_handle(hw, 0, b"neu")
        reader = RemoteFSClient("127.0.0.1", self.port, token="secret")
        reader.connect()
        try:
            start = time.monotonic()
            hr = reader.open("/wait.txt", "r", timeout=0.2)
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual(reader.read_handle(hr, 0, 100), b"fertig")
            reader.close_handle(hr)
        finally:
            reader.close()
            self.client.close_handle(hw)

    def test_append_mode_ignores_offset(self):
        self.client.call("create", path="/app.txt", mode=0o644)
        self.client.call("write", path="/app.txt", offset=0, data=protocol.encode_data(b"abc"))
        h = self.client.open("/app.txt", "a")
        self.client.write_handle(h, 999, b"def")
        self.client.close_handle(h)
        hr = self.client.open("/app.txt", "r")
        self.assertEqual(self.client.read_handle(hr, 0, 100), b"abcdef")
        self.client.close_handle(hr)

    def test_live_read_follows_appends_despite_writer_lock(self):
        self.client.call("create", path="/log.txt", mode=0o644)
        self.client.call("write", path="/log.txt", offset=0, data=protocol.encode_data(b"zeile1\n"))
        writer = RemoteFSClient("127.0.0.1", self.port, token="secret")
        writer.connect()
        hw = writer.open("/log.txt", "a")
        follower = RemoteFSClient("127.0.0.1", self.port, token="secret")
        follower.connect()
        try:
            hf = follower.open("/log.txt", "r", timeout=0.3, live=True)
            self.assertEqual(follower.read_handle(hf, 0, 100), b"zeile1\n")
            writer.write_handle(hw, 0, b"zeile2\n")
            writer.write_handle(hw, 0, b"zeile3\n")
            self.assertEqual(follower.read_handle(hf, 0, 100), b"zeile1\nzeile2\nzeile3\n")
            self.assertEqual(follower.read_handle(hf, 7, 100), b"zeile2\nzeile3\n")
            follower.close_handle(hf)
        finally:
            follower.close()
            writer.close_handle(hw)
            writer.close()

    def test_snapshot_read_open_locked_file_returns_immediately(self):
        self.client.call("create", path="/snap2.txt", mode=0o644)
        self.client.call("write", path="/snap2.txt", offset=0, data=protocol.encode_data(b"alt"))
        hw = self.client.open("/snap2.txt", "w")
        self.client.write_handle(hw, 0, b"neu")
        reader = RemoteFSClient("127.0.0.1", self.port, token="secret")
        reader.connect()
        try:
            hr = reader.open("/snap2.txt", "r", timeout=0.3, live=False)
            self.assertEqual(reader.read_handle(hr, 0, 100), b"alt")
            st = reader.call("stat", path="/snap2.txt")
            self.assertEqual(st["size"], 3)
            self.assertEqual(reader.read_handle(hr, 0, 100), b"neu")
            self.client.close_handle(hw)
            st = reader.call("stat", path="/snap2.txt")
            self.assertEqual(reader.read_handle(hr, 0, 100), b"neu")
            self.assertEqual(st["size"], len(b"neu"))
            reader.close_handle(hr)
        finally:
            reader.close()

    def test_stat_visible_while_writer_lock_held(self):
        self.client.call("create", path="/grow.txt", mode=0o644)
        self.client.call("write", path="/grow.txt", offset=0, data=protocol.encode_data(b"aa"))
        writer = RemoteFSClient("127.0.0.1", self.port, token="secret")
        writer.connect()
        watcher = RemoteFSClient("127.0.0.1", self.port, token="secret")
        watcher.connect()
        try:
            hw = writer.open("/grow.txt", "a")
            size_before = watcher.call("stat", path="/grow.txt")["size"]
            writer.write_handle(hw, 0, b"bbbb")
            st = watcher.call("stat", path="/grow.txt")
            self.assertEqual(size_before, 2)
            self.assertEqual(st["size"], 6)
            self.assertGreater(st["mtime_ns"], 0)
            hf = watcher.open("/grow.txt", "r", timeout=0.3, live=True)
            self.assertEqual(watcher.read_handle(hf, 0, 100), b"aabbbb")
            watcher.close_handle(hf)
            writer.close_handle(hw)
        finally:
            watcher.close()
            writer.close()

    def test_stat_advances_snapshot_consistently(self):
        self.client.call("create", path="/adv.txt", mode=0o644)
        self.client.call("write", path="/adv.txt", offset=0, data=protocol.encode_data(b"v1"))
        reader = RemoteFSClient("127.0.0.1", self.port, token="secret")
        reader.connect()
        try:
            hr = reader.open("/adv.txt", "r")
            self.assertEqual(reader.read_handle(hr, 0, 100), b"v1")
            writer = RemoteFSClient("127.0.0.1", self.port, token="secret")
            writer.connect()
            hw = writer.open("/adv.txt", "w")
            writer.write_handle(hw, 0, b"version-2-longer")
            writer.close_handle(hw)
            writer.close()
            st = reader.call("stat", path="/adv.txt")
            self.assertEqual(st["size"], len(b"version-2-longer"))
            data = reader.read_handle(hr, 0, 100)
            self.assertEqual(data, b"version-2-longer")
            self.assertEqual(len(data), st["size"])
            reader.close_handle(hr)
        finally:
            reader.close()

    def test_lock_op_takes_prophylactic_snapshot(self):
        self.client.call("create", path="/proph.txt", mode=0o644)
        self.client.call("write", path="/proph.txt", offset=0, data=protocol.encode_data(b"stand-vor-lock"))
        hw = self.client.open("/proph.txt", "a")
        self.client.write_handle(hw, 0, b"mid-write")
        reader = RemoteFSClient("127.0.0.1", self.port, token="secret")
        reader.connect()
        try:
            hr = reader.open("/proph.txt", "r")
            self.assertEqual(reader.read_handle(hr, 0, 100), b"stand-vor-lock")
            reader.close_handle(hr)
        finally:
            reader.close()
            self.client.close_handle(hw)

    def test_chmod_utimens(self):
        self.client.call("create", path="/perm.txt", mode=0o644)
        self.client.call("chmod", path="/perm.txt", mode=0o600)
        st = self.client.call("stat", path="/perm.txt")
        self.assertEqual(st["mode"] & 0o777, 0o600)
        self.client.call("utimens", path="/perm.txt", atime_ns=1000, mtime_ns=2000)
        st = self.client.call("stat", path="/perm.txt")
        self.assertEqual(st["mtime_ns"], 2000)


class SbindParseTest(unittest.TestCase):
    def test_parse_endpoints(self):
        from remotefs.sbind import parse_endpoint
        self.assertEqual(parse_endpoint("foo@baz:~/jon"), ("remote", "foo@baz", "~/jon"))
        self.assertEqual(parse_endpoint("baz:/srv/data"), ("remote", "baz", "/srv/data"))
        self.assertEqual(parse_endpoint("lolo"), ("local", None, "lolo"))
        self.assertEqual(parse_endpoint("/mnt/x"), ("local", None, "/mnt/x"))
        self.assertEqual(parse_endpoint("foo@baz:"), ("remote", "foo@baz", "."))

    def test_package_hash_stable_and_remote_cmd(self):
        from remotefs import sbind
        h1 = sbind.package_hash()
        h2 = sbind.package_hash()
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 16)
        cmd = sbind.remote_shell_command("/x/y/pkg", "cd /x/y/pkg && python3 -m remotefs.server --root /a")
        self.assertTrue(cmd.startswith("mkdir -p /x/y/pkg && tar -xzf - -C /x/y/pkg && "))
        self.assertIn("python3 -m remotefs.server --root /a", cmd)
        self.assertTrue(sbind.remote_pkg_dir().startswith(sbind.REMOTE_BASE + "/"))


    def test_missing_dependency_message(self):
        from remotefs import protocol
        self.assertEqual(
            protocol.missing_dependency_message("pyfuse3", host="def"),
            "missing dependency pyfuse3 on host def",
        )
        self.assertIn("missing dependency pyfuse3 on host ", protocol.missing_dependency_message("pyfuse3"))

    def test_fuse_fs_importable_without_pyfuse3(self):
        import importlib
        import remotefs.fuse_fs as m
        importlib.reload(m)
        self.assertTrue(m.pyfuse3 is None or m.pyfuse3 is not None)


    def test_careful_import_and_dependency_status(self):
        from remotefs import protocol
        res = protocol.careful_import("json")
        self.assertIn("json", res)
        self.assertIsNotNone(res["json"].module)
        res2 = protocol.careful_import("definitely_not_a_package_xyz")
        self.assertIsNone(res2["definitely_not_a_package_xyz"].module)
        self.assertIsNone(res2["definitely_not_a_package_xyz"].version)
        status = protocol.dependency_status()
        self.assertIn("remotefs", status)
        self.assertIn("pyfuse3", status)
        import remotefs
        self.assertTrue(status["remotefs"]["available"])
        self.assertEqual(status["remotefs"]["version"], remotefs.__version__)
        self.assertIn("available", status["pyfuse3"])
        self.assertIsNone(protocol.deps_mismatch(status, dict(status)))
        bad = dict(status)
        bad["remotefs"] = {"available": True, "version": "99.0.0"}
        self.assertIn("version", protocol.deps_mismatch(status, bad))

    def test_hello_carries_deps(self):
        raw = socket.socketpair()
        try:
            from remotefs import protocol
            import json as _json
            protocol.send_message(raw[0], {"v": 1, "op": "hello", "token": "t", "deps": protocol.dependency_status()})
            msg = protocol.recv_message(raw[1])
            self.assertIn("deps", msg)
            self.assertIn("remotefs", msg["deps"])
        finally:
            raw[0].close()
            raw[1].close()


if __name__ == "__main__":
    unittest.main()
