"""Check sidecar rejection and recovery on a disposable Unix socket."""

from __future__ import annotations

import argparse
import base64
import errno
import hmac
import json
import logging
import os
import selectors
import socket
import stat
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "target/debug/contextplay-sidecar"
READY = b"ContextPlay sidecar ready"
KEY_ENV = "CONTEXTPLAY_TEST_SIDECAR_KEY"
MAX_INPUT = 262_144
HEADER = struct.Struct(">I")


def _read(peer: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            raise EOFError("sidecar closed before the complete frame")
        data.extend(chunk)
    return bytes(data)


class SidecarFaults(unittest.TestCase):
    """Verify the real server with only synthetic data and ephemeral keys."""

    def setUp(self) -> None:
        """Create a private socket directory and independent key for each case."""
        temp = tempfile.TemporaryDirectory(prefix="cp-fault-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.path = self.directory / "test.sock"
        self.config = self.directory / "sidecar.yaml"
        self.key = os.urandom(32)
        self.encoded = base64.b64encode(self.key)
        self.env = {KEY_ENV: self.encoded.decode("ascii")}
        self.command = [str(BINARY), "--config", str(self.config)]
        self._configure()
        planner = json.loads((ROOT / "sdk/fixtures/planner.json").read_bytes())[0]
        self.plan = json.dumps(planner["input"], ensure_ascii=False).encode()
        self.expected = planner["expected"]

    def _configure(
        self, path: Path | None = None, connections: int = 2, timeout: int = 1000,
    ) -> None:
        # JSON quoting preserves the literal socket path in YAML.
        self.config.write_text(json.dumps({
            "socket": str(path or self.path), "key_env": KEY_ENV,
            "max_connections": connections, "timeout_ms": timeout,
        }), encoding="utf-8")

    def _reject_start(self, env: dict[str, str] | None = None, reason: bytes = b"socket unavailable") -> None:
        result = subprocess.run(
            self.command, env=self.env if env is None else env,
            capture_output=True, timeout=4, check=False,
        )
        self.assertGreater(result.returncode, 0)
        self.assertIn(reason, result.stderr)
        self.assertNotIn(READY, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(self.encoded, result.stderr)

    def _start(self) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            self.command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._stop, process)
        with selectors.DefaultSelector() as selector:
            assert process.stderr is not None
            selector.register(process.stderr, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), "sidecar startup timed out")
            self.assertIn(READY, process.stderr.readline())
        info = self.path.lstat()
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_uid, os.geteuid())
        return process

    @staticmethod
    def _stop(process: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
        if process.poll() is None:
            process.terminate()
        try:
            return process.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise

    def _connect(self) -> socket.socket:
        peer = socket.socket(socket.AF_UNIX)
        peer.settimeout(2)
        try:
            peer.connect(str(self.path))
        except OSError:
            peer.close()
            raise
        return peer

    def _mac(self, *parts: bytes) -> bytes:
        return hmac.digest(self.key, b"".join(parts), "sha256")

    @staticmethod
    def _hello(op: int = 1) -> bytes:
        return b"CP01" + bytes((op,)) + os.urandom(32)

    def _challenge(self, peer: socket.socket, hello: bytes) -> bytes:
        peer.sendall(hello)
        return self._read_challenge(peer, hello)

    def _read_challenge(self, peer: socket.socket, hello: bytes) -> bytes:
        challenge = _read(peer, 64)
        self.assertTrue(hmac.compare_digest(
            challenge[32:], self._mac(b"server", hello, challenge[:32]),
        ))
        return challenge

    def _request(self, hello: bytes, challenge: bytes, payload: bytes) -> bytes:
        body = HEADER.pack(len(payload)) + payload
        return body + self._mac(b"request", hello, challenge[:32], body)

    def _reply(
        self, peer: socket.socket, hello: bytes, challenge: bytes, request: bytes,
    ) -> bytes:
        header = _read(peer, HEADER.size)
        (length,) = HEADER.unpack(header)
        self.assertLessEqual(length, 263_168 if hello[4] == 1 else 16_777_216)
        body = _read(peer, length)
        expected = self._mac(b"response", hello, challenge[:32], request[-32:], header, body)
        self.assertTrue(hmac.compare_digest(_read(peer, 32), expected))
        self.assertEqual(peer.recv(1), b"")
        return body

    def _valid(self, op: int, payload: bytes, *, wait_for_eof: bool = False) -> bytes:
        hello = self._hello(op)
        with self._connect() as peer:
            challenge = self._challenge(peer, hello)
            request = self._request(hello, challenge, payload)
            peer.sendall(request)
            if wait_for_eof:
                peer.settimeout(0.15)
                with self.assertRaises(TimeoutError):
                    peer.recv(1)
                peer.settimeout(2)
            peer.shutdown(socket.SHUT_WR)
            return self._reply(peer, hello, challenge, request)

    def _closed(self, peer: socket.socket) -> None:
        try:
            self.assertEqual(peer.recv(1), b"", "rejected frame produced bytes")
        except ConnectionResetError:
            pass

    def _reject(self, peer: socket.socket, data: bytes) -> None:
        try:
            peer.sendall(data)
            try:
                peer.shutdown(socket.SHUT_WR)
            except OSError as error:
                # macOS reports ENOTCONN when the server has already closed the rejected peer.
                if error.errno != errno.ENOTCONN:
                    raise
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._closed(peer)

    def test_startup(self) -> None:
        """Fail on invalid secrets, out-of-range limits, and relative paths."""
        for env in ({}, {KEY_ENV: "invalid!"}, {KEY_ENV: base64.b64encode(b"x" * 31).decode()}):
            self._reject_start(env, b"invalid settings")
        for connections, timeout in ((0, 1000), (33, 1000), (2, 0), (2, 60_001)):
            with self.subTest(connections=connections, timeout=timeout):
                self._configure(connections=connections, timeout=timeout)
                self._reject_start(reason=b"invalid settings")
        self._configure(path=Path("test.sock"))
        self._reject_start(reason=b"invalid settings")
        self.assertFalse(self.path.exists())

    def test_bad_paths(self) -> None:
        """Reject nonprivate or aliased parents and preserve occupied entries."""
        parent = self.directory / "parent"
        parent.mkdir(mode=0o700)
        self._configure(path=parent / self.path.name)
        for mode in (0o755, 0o770):
            parent.chmod(mode)
            self._reject_start()
        parent.chmod(0o700)
        occupied, self.path = self.path, parent / self.path.name
        self._stop(self._start())  # The same path is accepted once its parent is private.
        self.path = occupied
        alias = self.directory / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        for directory in (alias, parent / ".."):
            self._configure(path=directory / self.path.name)
            self._reject_start()
        self.assertFalse((parent / self.path.name).exists())
        self._configure()
        self.path.write_bytes(b"fixture data")
        self._reject_start()
        self.assertEqual(self.path.read_bytes(), b"fixture data")
        self.path.unlink()
        destination = self.directory / "absent"
        self.path.symlink_to(destination)
        self._reject_start()
        self.assertEqual(self.path.readlink(), destination)
        self.assertFalse(destination.exists())

    def test_binder_and_cleanup(self) -> None:
        """Reject a second binder and remove the original socket on shutdown."""
        process = self._start()
        before = self.path.lstat()
        self._reject_start()
        self.assertEqual(self.path.lstat().st_ino, before.st_ino)
        self.assertEqual(json.loads(self._valid(1, self.plan)), self.expected)
        self._stop(process)
        self.assertFalse(self.path.exists())

    def test_replaced_path(self) -> None:
        """Preserve a replacement when the original listener stops."""
        process = self._start()
        displaced = self.directory / "original.sock"
        self.path.rename(displaced)
        self.path.write_bytes(b"fixture replacement")
        self._stop(process)
        self.assertEqual(self.path.read_bytes(), b"fixture replacement")
        self.assertTrue(stat.S_ISSOCK(displaced.lstat().st_mode))

    def test_operations(self) -> None:
        """Authenticate both operations and require EOF at the full input limit."""
        self._start()
        reply = self._valid(1, self.plan.ljust(MAX_INPUT), wait_for_eof=True)
        self.assertEqual(json.loads(reply), self.expected)
        renderer = json.loads((ROOT / "sdk/fixtures/renderer.json").read_bytes())
        reply = self._valid(2, json.dumps(renderer["base"]).encode())
        self.assertIs(json.loads(reply).get("ok"), True)

    def test_malformed_frames(self) -> None:
        """Close on invalid versions, operations, partial frames and trailing bytes."""
        self._start()
        hello = self._hello()
        for data in (b"CP02" + hello[4:], self._hello(0), self._hello(3), hello[:-1]):
            with self._connect() as peer:
                self._reject(peer, data)
        for case in ("partial length", "partial body", "partial MAC", "trailing"):
            with self.subTest(case=case), self._connect() as peer:
                challenge = self._challenge(peer, hello)
                request = self._request(hello, challenge, self.plan)
                frames = {
                    "partial length": request[:3], "partial body": request[:6],
                    "partial MAC": request[:-1],
                    "trailing": request + b" ",
                }
                self._reject(peer, frames[case])
        with self._connect() as peer:
            self._challenge(peer, hello)
            peer.settimeout(0.4)
            peer.sendall(HEADER.pack(MAX_INPUT + 1))
            self._closed(peer)
        self.assertEqual(json.loads(self._valid(1, self.plan)), self.expected)

    def test_authentication_and_privacy(self) -> None:
        """Reject altered, reflected, and previous-session frames without disclosing data."""
        process = self._start()
        payload = b'{"synthetic":"private-sidecar-fault-canary"}'
        hello = self._hello()
        with self._connect() as peer:
            previous = self._challenge(peer, hello)
            original = self._request(hello, previous, payload)
            peer.sendall(original)
            peer.shutdown(socket.SHUT_WR)
            self._reply(peer, hello, previous, original)
        for case in ("altered body", "altered MAC", "reflection", "replay"):
            with self.subTest(case=case), self._connect() as peer:
                challenge = self._challenge(peer, hello)
                self.assertNotEqual(challenge[:32], previous[:32])
                request = self._request(hello, challenge, payload)
                frames = {
                    "altered body": request.replace(b"private-", b"changed-", 1),
                    "altered MAC": request[:-1] + bytes((request[-1] ^ 1,)),
                    "reflection": request[:-32] + challenge[32:],
                    "replay": original,
                }
                self._reject(peer, frames[case])
        stdout, stderr = self._stop(process)
        self.assertEqual(stdout, b"")
        for value in (self.key, hello[5:], original[-32:], b"sidecar-fault-canary"):
            for encoded in (value, value.hex().encode(), base64.b64encode(value)):
                self.assertNotIn(encoded, stderr)

    def test_connection_limit_and_deadline(self) -> None:
        """Release capacity after incomplete sessions expire across repeated reads."""
        self._start()
        with self._connect() as first, self._connect() as second, self._connect() as queued:
            start = time.monotonic()
            hello = self._hello()
            first.sendall(hello[:4])
            self._challenge(second, self._hello())
            time.sleep(0.55)
            first.sendall(hello[4:])
            self._read_challenge(first, hello)
            hello = self._hello()
            queued.sendall(hello)
            queued.settimeout(0.25)
            with self.assertRaises(TimeoutError):
                queued.recv(1)

            first.sendall(HEADER.pack(100_000))
            first.settimeout(0.075)
            while time.monotonic() - start < 1.7:
                try:
                    first.sendall(b" ")
                    self._closed(first)
                    break
                except TimeoutError:
                    continue
                except (BrokenPipeError, ConnectionResetError):
                    break
            else:
                self.fail("trickled bytes extended the connection deadline")
            self.assertGreaterEqual(time.monotonic() - start, 0.75)
            self._closed(second)

            queued.settimeout(2)
            challenge = self._read_challenge(queued, hello)
            request = self._request(hello, challenge, self.plan)
            queued.sendall(request)
            queued.shutdown(socket.SHUT_WR)
            self.assertEqual(json.loads(self._reply(queued, hello, challenge, request)), self.expected)


def main() -> None:
    """Run the offline checks against the local binary."""
    global BINARY
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=BINARY)
    args = parser.parse_args()
    if not args.binary.is_file():
        parser.error(f"sidecar binary missing: {args.binary}")
    BINARY = args.binary.resolve(strict=True)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    tests = unittest.defaultTestLoader.loadTestsFromTestCase(SidecarFaults)
    if not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful():
        raise SystemExit(1)
    logging.getLogger(__name__).info("sidecar fault checks passed")


if __name__ == "__main__":
    main()
