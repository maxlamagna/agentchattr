"""Only the account that runs a room may connect to it (ad-ubmv).

Loopback is shared by every account on a Mac. These tests run the REAL server and the REAL
proxy. No second macOS account is needed: "another account" is played by making the guard look for
the callers of a different account (uid 0), so this process's own connections are foreign to it.
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for folder in (ROOT, TESTS_DIR):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import harness  # noqa: E402
import local_peer  # noqa: E402
from mcp_proxy import McpIdentityProxy  # noqa: E402

MAC = sys.platform == "darwin"
INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})


def raw(port, request, timeout=5, address="127.0.0.1", to_end=False):
    """The answer to one raw request, b"" for a connection closed without one; to_end: until the port closes it."""
    with socket.create_connection((address, port), timeout=timeout) as s:
        got = b""
        try:
            s.sendall(request)
            while to_end or b"\r\n\r\n" not in got:
                part = s.recv(65536)
                if not part:
                    break
                got += part
            return got
        except (ConnectionResetError, BrokenPipeError):     # closed with our request unread
            return got


def http_request(port, method, path, body="", **headers):
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Content-Length: {len(body)}"]
    lines += [f"{k.replace('_', '-')}: {v}" for k, v in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()


@unittest.skipUnless(MAC, "the guard is macOS-only")
class OwnerLookup(unittest.TestCase):
    def pair(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        client = socket.create_connection(server.getsockname())
        self.addCleanup(client.close)
        accepted, peer = server.accept()
        self.addCleanup(accepted.close)
        return client, peer, accepted.getsockname()

    def test_this_accounts_connection_is_found(self):
        _, peer, local = self.pair()
        self.assertTrue(local_peer.is_own(peer, local))

    def test_a_connection_of_another_process_of_this_account_is_found(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        child = subprocess.Popen(
            [sys.executable, "-c", "import socket,sys;"
             f"s=socket.create_connection(('127.0.0.1',{server.getsockname()[1]}));sys.stdin.read()"],
            stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        accepted, peer = server.accept()
        self.addCleanup(accepted.close)
        self.assertTrue(local_peer.is_own(peer, accepted.getsockname()))

    def test_another_accounts_connection_is_not_found(self):
        _, peer, local = self.pair()
        with mock.patch.object(local_peer.os, "getuid", return_value=0):
            self.assertFalse(local_peer.is_own(peer, local))

    def test_all_four_ends_must_match(self):
        """A caller may choose its source port, so a port that this account uses elsewhere proves nothing."""
        _, (ip, port), (local_ip, local_port) = self.pair()
        self.assertFalse(local_peer.is_own((ip, port), (local_ip, local_port ^ 1)))
        self.assertFalse(local_peer.is_own((ip, port ^ 1), (local_ip, local_port)))
        self.assertFalse(local_peer.is_own(("127.0.0.2", port), (local_ip, local_port)))
        self.assertFalse(local_peer.is_own((ip, port), ("127.0.0.2", local_port)))

    def test_a_closed_connection_is_not_found(self):
        client, peer, local = self.pair()
        client.close()
        self.assertFalse(local_peer.is_own(peer, local))

    def test_a_connection_relayed_for_a_container_is_not_this_accounts(self):
        _, peer, local = self.pair()
        for app in ("/Applications/OrbStack.app/Contents/Frameworks/x", "/Applications/Docker.app/Contents/MacOS/y"):
            with mock.patch.object(local_peer, "_path", return_value=app):
                self.assertFalse(local_peer.is_own(peer, local), app)

    def test_a_relay_whose_program_file_was_replaced_is_known_by_its_name(self):
        """macOS gives no path for a running program whose file is gone; the agents' own programs are updated too."""
        _, peer, local = self.pair()
        for name, own in (("OrbStack Helper", False), ("com.docker.backend", False), ("agy", True)):
            with mock.patch.object(local_peer, "_path", return_value=""), \
                    mock.patch.object(local_peer, "_name", return_value=name):
                self.assertIs(local_peer.is_own(peer, local), own, name)

    def test_a_failed_lookup_is_a_refusal(self):
        _, peer, local = self.pair()
        with mock.patch.object(local_peer, "is_own", side_effect=OSError), self.assertLogs(local_peer.log, "WARNING"):
            self.assertFalse(local_peer.allowed(peer, local))

    def test_ipv6_loopback(self):
        try:
            server = socket.create_server(("::1", 0), family=socket.AF_INET6)
        except OSError:
            self.skipTest("no IPv6 loopback here")
        self.addCleanup(server.close)
        client = socket.create_connection(server.getsockname()[:2])
        self.addCleanup(client.close)
        accepted, peer = server.accept()
        self.addCleanup(accepted.close)
        self.assertTrue(local_peer.is_own(peer, accepted.getsockname()))
        with mock.patch.object(local_peer.os, "getuid", return_value=0):
            self.assertFalse(local_peer.is_own(peer, accepted.getsockname()))


class WhereItApplies(unittest.TestCase):
    def on(self, platform, host, switch=None):
        env = {} if switch is None else {local_peer.SWITCH: switch}
        with mock.patch.object(local_peer.sys, "platform", platform), \
                mock.patch.dict(os.environ, env):
            if switch is None:
                os.environ.pop(local_peer.SWITCH, None)
            return local_peer.enabled(host)

    def test_a_loopback_room_on_a_mac(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertTrue(self.on("darwin", host), host)

    def test_not_elsewhere(self):
        self.assertFalse(self.on("linux", "127.0.0.1"))      # a sandbox box: one account, one room
        self.assertFalse(self.on("darwin", "0.0.0.0"))       # --allow-network has its own warning

    def test_only_the_exact_word_switches_it_off(self):
        self.assertFalse(self.on("darwin", "127.0.0.1", "off"))
        for word in ("", "0", "no", "OFF "):
            self.assertTrue(self.on("darwin", "127.0.0.1", word), repr(word))


class ForeignServer(harness.Server):
    """The real run.py, whose guard looks for callers of uid 0: to it, every test request is foreign."""

    def _launch(self):
        starter = self.tmp / "foreign.py"
        starter.write_text(textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(ROOT)!r})
            import local_peer
            local_peer.self_test = lambda: None          # it would rightly fail for uid 0
            local_peer.os = type("os", (), {{"getuid": staticmethod(lambda: 0), "environ": local_peer.os.environ}})
            import run
            run.main()
            """))
        self._log_fh = open(self.log_path, "wb")
        self.proc = subprocess.Popen([harness.PYTHON, str(starter)], cwd=str(self.tmp), env=self.env,
                                     stdout=self._log_fh, stderr=subprocess.STDOUT)
        try:
            for port in (self.port, self.mcp_http_port, self.mcp_sse_port):
                harness.poll_until(lambda: self._listens(port), 30, f"port {port} to listen")
        except Exception:
            self.stop()
            raise

    def _listens(self, port):
        if self.proc.poll() is not None:
            raise AssertionError(f"server exited rc={self.proc.returncode}; log:\n{self.log()}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            return False


@unittest.skipUnless(MAC, "the guard is macOS-only")
class RealServer(unittest.TestCase):
    def start(self, kind):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = kind(Path(tmp.name))
        self.addCleanup(server.stop)
        return server

    def requests(self, server):
        upgrade = dict(Connection="Upgrade", Upgrade="websocket", Sec_WebSocket_Version="13",
                       Sec_WebSocket_Key="dGhlIHNhbXBsZSBub25jZQ==")
        mcp = dict(Content_Type="application/json", Accept="application/json, text/event-stream")
        register = json.dumps({"base": "claude"})
        calls = {
            "index page": (server.port, "GET", "/", "", {}),
            "static file": (server.port, "GET", "/static/chat.js", "", {}),
            "roles": (server.port, "GET", "/api/roles", "", {}),
            "registration": (server.port, "POST", "/api/register", register, dict(Content_Type="application/json")),
            "trigger with the right token": (server.port, "POST", "/api/trigger-agent", "{}", dict(
                Content_Type="application/json", X_Session_Token=server.session_token)),
            "websocket with the right token": (server.port, "GET", f"/ws?token={server.session_token}", "", upgrade),
            "MCP over HTTP": (server.mcp_http_port, "POST", "/mcp", INITIALIZE, mcp),
            "MCP over SSE": (server.mcp_sse_port, "GET", "/sse", "", dict(Accept="text/event-stream")),
        }
        return {what: (port, http_request(port, method, path, body, **headers))
                for what, (port, method, path, body, headers) in calls.items()}

    def test_another_account_gets_nothing_from_any_port(self):
        server = self.start(ForeignServer)
        for what, (port, request) in self.requests(server).items():
            with self.subTest(what):
                answer = raw(port, request, to_end=True)
                self.assertTrue(answer.startswith(b"HTTP/1.1 403 "), answer[:200])
                self.assertNotIn(server.session_token.encode(), answer)
        self.assertFalse((server.data_dir / "claude_queue.jsonl").exists())
        self.assertNotIn('"claude"', (server.data_dir / "registry.json").read_text()
                         if (server.data_dir / "registry.json").exists() else "")

    def test_this_account_is_served_on_every_port(self):
        """The positive control: the very same requests, an unchanged server."""
        server = self.start(harness.Server)
        want = {"trigger with the right token": b"HTTP/1.1 400 ", "websocket with the right token": b"HTTP/1.1 101 "}
        for what, (port, request) in self.requests(server).items():
            with self.subTest(what):
                answer = raw(port, request)
                self.assertTrue(answer.startswith(want.get(what, b"HTTP/1.1 200 ")), answer[:200])

    def test_the_room_holds_both_addresses_of_its_localhost_bookmark(self):
        """A browser tries ::1 first. Whoever listens there serves the page that then talks to the room as its user."""
        server = self.start(harness.Server)
        self.assertTrue(raw(server.port, http_request(server.port, "GET", "/"), address="::1").startswith(b"HTTP/1.1 200 "))
        for address, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
            with self.subTest(address), self.assertRaises(OSError):
                socket.create_server((address, server.port), family=family).close()

    def test_a_room_whose_bookmark_somebody_else_holds_does_not_start(self):
        with tempfile.TemporaryDirectory() as tmp, \
                socket.create_server(("::1", 0), family=socket.AF_INET6) as other:
            env = harness.scrubbed_env(AGENTCHATTR_DATA_DIR=Path(tmp) / "data", AGENTCHATTR_PORT=other.getsockname()[1],
                                       AGENTCHATTR_MCP_HTTP_PORT=harness.free_port(),
                                       AGENTCHATTR_MCP_SSE_PORT=harness.free_port())
            done = subprocess.run([harness.PYTHON, str(ROOT / "run.py")], env=env, cwd=tmp, capture_output=True,
                                  text=True, timeout=20)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("address already in use", done.stdout + done.stderr)

    def test_a_refusal_is_logged_without_a_token(self):
        server = self.start(ForeignServer)
        raw(server.port, http_request(server.port, "GET", f"/ws?token={server.session_token}"))
        line = harness.poll_until(
            lambda: [l for l in server.log().splitlines() if "refused a connection" in l], 5, "the refusal in the log")
        self.assertNotIn(server.session_token, " ".join(line))

    def test_a_server_that_cannot_tell_accounts_apart_does_not_start(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        starter = Path(tmp.name) / "broken.py"
        starter.write_text(f"import sys; sys.path.insert(0, {str(ROOT)!r})\nimport local_peer\n"
                           "local_peer.is_own = lambda peer, local: False\nimport run\nrun.main()\n")
        env = harness.scrubbed_env(AGENTCHATTR_DATA_DIR=Path(tmp.name) / "data", AGENTCHATTR_PORT=harness.free_port(),
                                   AGENTCHATTR_MCP_HTTP_PORT=harness.free_port(),
                                   AGENTCHATTR_MCP_SSE_PORT=harness.free_port())
        done = subprocess.run([sys.executable, str(starter)], env=env, cwd=tmp.name, capture_output=True, text=True,
                              timeout=20)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(local_peer.SWITCH, done.stdout + done.stderr)


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_DELETE = do_GET


@unittest.skipUnless(MAC, "the guard is macOS-only")
class ProxyPort(unittest.TestCase):
    """An agent's proxy adds that agent's token to whatever it forwards."""

    def setUp(self):
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.upstream.seen = []
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.proxy = McpIdentityProxy(f"http://127.0.0.1:{self.upstream.server_address[1]}", "/mcp",
                                      "codex", "nonsecret-test-token")
        self.assertTrue(self.proxy.start())
        self.addCleanup(self.proxy.stop)

    def ask(self, method):
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, "/mcp", body=b"{}" if method == "POST" else None)
        return connection.getresponse().status

    def test_this_account_is_forwarded(self):
        self.assertEqual([self.ask(m) for m in ("POST", "GET", "DELETE")], [200, 200, 200])
        self.assertEqual(self.upstream.seen, ["Bearer nonsecret-test-token"] * 3)

    def test_another_account_is_never_forwarded(self):
        with mock.patch.object(local_peer.os, "getuid", return_value=0):
            for method in ("POST", "GET", "DELETE"):
                with self.subTest(method), self.assertRaises((http.client.HTTPException, OSError)):
                    self.ask(method)
        self.assertEqual(self.upstream.seen, [])


if __name__ == "__main__":
    unittest.main()
