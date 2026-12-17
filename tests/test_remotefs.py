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

    def test_chmod_utimens(self):
        self.client.call("create", path="/perm.txt", mode=0o644)
        self.client.call("chmod", path="/perm.txt", mode=0o600)
        st = self.client.call("stat", path="/perm.txt")
        self.assertEqual(st["mode"] & 0o777, 0o600)
        self.client.call("utimens", path="/perm.txt", atime_ns=1000, mtime_ns=2000)
        st = self.client.call("stat", path="/perm.txt")
        self.assertEqual(st["mtime_ns"], 2000)


if __name__ == "__main__":
    unittest.main()
