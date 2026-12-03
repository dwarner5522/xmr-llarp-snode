"""Unit tests for the Monero RPC client, node checks, amounts and wallet config.

A fake Monero server answers like monerod / monero-wallet-rpc, including digest auth with a
nonce tied to the TCP connection (the real servers do that, and urllib's digest handler
can't cope with it).
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="xmrsnode-test-")
os.environ["XDG_CONFIG_HOME"] = TMP  # before importing: settings paths are module constants
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xmrsnode import daemon, settings, wallet  # noqa: E402
from xmrsnode.rpc import MoneroRpc, RpcError  # noqa: E402

USER, PASSWORD = "snode", "s3cret"


class FakeMonero(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, like the real servers
    get_info = {}
    require_login = True

    def log_message(self, *_args):
        pass

    def _challenge(self):
        self.nonce = os.urandom(8).hex()
        self.send_response(401)
        for alg in ("MD5", "MD5-sess"):
            self.send_header("WWW-Authenticate", f'Digest qop="auth",algorithm={alg},realm="monero-rpc",nonce="{self.nonce}",stale=false')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Digest "):
            return False
        f = {k: a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', auth[7:])}
        if f.get("nonce") != getattr(self, "nonce", None):  # nonce belongs to this connection
            return False
        h = lambda t: hashlib.md5(t.encode()).hexdigest()  # noqa: E731
        ha1 = h(f"{USER}:monero-rpc:{PASSWORD}")
        ha2 = h(f"POST:{f['uri']}")
        return f.get("response") == h(f"{ha1}:{f['nonce']}:{f['nc']}:{f['cnonce']}:auth:{ha2}")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.require_login and not self._authorized():
            return self._challenge()
        if self.path == "/get_info":
            reply = dict(self.get_info, status="OK")
        else:
            method = body["method"]
            if method == "get_version":
                reply = {"jsonrpc": "2.0", "id": body["id"], "result": {"version": 65567, "release": True}}
            else:
                reply = {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -1, "message": f"no {method}"}}
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server:
    def __init__(self, require_login=True, get_info=None):
        handler = type("H", (FakeMonero,), {"require_login": require_login, "get_info": get_info or {}})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class RpcTests(unittest.TestCase):
    def setUp(self):
        self.srv = Server()

    def tearDown(self):
        self.srv.close()

    def test_digest_login_over_kept_alive_connection(self):
        rpc = MoneroRpc("127.0.0.1", self.srv.port, login=f"{USER}:{PASSWORD}")
        self.assertEqual(rpc.call("get_version")["version"], 65567)
        self.assertEqual(rpc.call("get_version")["version"], 65567)  # reuses the challenge

    def test_wrong_and_missing_login(self):
        with self.assertRaisesRegex(RpcError, "login refused"):
            MoneroRpc("127.0.0.1", self.srv.port, login=f"{USER}:nope").call("get_version")
        with self.assertRaisesRegex(RpcError, "login required"):
            MoneroRpc("127.0.0.1", self.srv.port).call("get_version")

    def test_rpc_error_and_unreachable(self):
        rpc = MoneroRpc("127.0.0.1", self.srv.port, login=f"{USER}:{PASSWORD}")
        with self.assertRaisesRegex(RpcError, "no transfer"):
            rpc.call("transfer")
        with self.assertRaisesRegex(RpcError, "can't reach"):
            MoneroRpc("127.0.0.1", 1, timeout=2).call("get_version")


class DaemonTests(unittest.TestCase):
    def check(self, network, **get_info):
        srv = Server(require_login=False, get_info=get_info)
        try:
            return daemon.check(MoneroRpc("127.0.0.1", srv.port), network)
        finally:
            srv.close()

    def test_good_node(self):
        info, problems = self.check("stagenet", nettype="stagenet", height=100, target_height=100, synchronized=True, restricted=True)
        self.assertEqual(problems, [])
        self.assertEqual(info["version"], "hidden")

    def test_wrong_network_and_syncing(self):
        _, problems = self.check("stagenet", nettype="mainnet", height=10, target_height=500, synchronized=False)
        self.assertEqual(len(problems), 2)
        self.assertIn("mainnet", problems[0])
        self.assertIn("block 10 of 500", problems[1])

    def test_unreachable(self):
        info, problems = daemon.check(MoneroRpc("127.0.0.1", 1, timeout=2), "stagenet")
        self.assertIsNone(info)
        self.assertIn("can't reach", problems[0])

    def test_trust(self):
        self.assertTrue(daemon.is_local("127.0.0.1"))
        self.assertTrue(daemon.is_local("192.168.1.20"))
        self.assertFalse(daemon.is_local("8.8.8.8"))
        s = settings.Settings()
        s.values.update(daemon_host="8.8.8.8", daemon_trusted=None)
        self.assertFalse(daemon.trusted(s))
        s.values["daemon_trusted"] = True
        self.assertTrue(daemon.trusted(s))


class AmountTests(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(wallet.to_atomic("1.5"), 1_500_000_000_000)
        self.assertEqual(wallet.to_atomic("0.000000000001"), 1)
        self.assertEqual(wallet.to_xmr(0), "0.000000000000")
        self.assertEqual(wallet.to_xmr(1_500_000_000_000), "1.500000000000")

    def test_refuses_bad_amounts(self):
        for bad in ("0", "-1", "abc", "1e400", "0.0000000000001", "nan"):
            with self.assertRaises(wallet.WalletError, msg=bad):
                wallet.to_atomic(bad)


class ConfigTests(unittest.TestCase):
    def test_wallet_rpc_config(self):
        s = settings.Settings()
        s.values.update(network="stagenet", daemon_host="192.168.1.20", daemon_port=None, daemon_login="u:p",
                        daemon_ssl=True, daemon_trusted=None, daemon_proxy="127.0.0.1:9050")
        w = wallet.Wallet(s)
        path = w.write_config(38093, "snode:x")
        text = path.read_text()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for line in ("daemon-address=192.168.1.20:38081", "rpc-bind-ip=127.0.0.1", "rpc-bind-port=38093",
                     "rpc-login=snode:x", "stagenet=1", "trusted-daemon=1", "daemon-login=u:p",
                     "daemon-ssl=enabled", "proxy=127.0.0.1:9050"):
            self.assertIn(line + "\n", text)

        s.values.update(network="mainnet", daemon_host="8.8.8.8", daemon_ssl=False, daemon_login="", daemon_proxy="")
        text = w.write_config(18093, "snode:y").read_text()
        self.assertIn("untrusted-daemon=1\n", text)
        self.assertNotIn("stagenet", text)
        self.assertNotIn("testnet", text)

    def test_wallet_dir_per_network(self):
        s = settings.Settings()
        s.values["network"] = "stagenet"
        self.assertEqual(s.wallet_dir().name, "stagenet")
        s.values["network"] = "mainnet"
        self.assertEqual(s.wallet_dir().name, "mainnet")

    def test_setting_validation(self):
        s = settings.Settings()
        with self.assertRaises(ValueError):
            s.set("network", "bitcoin")
        with self.assertRaises(ValueError):
            s.set("wallet_name", "../evil")
        with self.assertRaises(KeyError):
            s.set("nope", 1)
        s.set("daemon_trusted", "no")
        self.assertIs(s["daemon_trusted"], False)


if __name__ == "__main__":
    unittest.main()
