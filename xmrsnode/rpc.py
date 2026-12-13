"""Monero's HTTP RPC, shared by monerod and monero-wallet-rpc: JSON-RPC 2.0 on /json_rpc
plus a few plain JSON endpoints (/get_info, ...). Both use HTTP digest auth when a login is
set. Standard library only."""

import hashlib
import http.client
import json
import os
import re
import ssl


class RpcError(Exception):
    pass


class MoneroRpc:
    def __init__(self, host, port, login="", use_ssl=False, timeout=30):
        self.host, self.port, self.use_ssl = host, int(port), use_ssl
        self.base = f"{'https' if use_ssl else 'http'}://{host}:{port}"
        self.timeout = timeout
        self.user, _, self.password = login.partition(":")
        self.login = bool(login)
        self._conn = None
        self._challenge = None  # the last digest challenge, reused until it goes stale
        self._nc = 0
        self._id = 0

    def _connection(self):
        if self._conn is None:
            if self.use_ssl:
                # remote nodes use self-signed certificates; Monero itself accepts them by default
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                self._conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx)
            else:
                self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # Digest auth (RFC 7616, MD5, qop=auth) is done here rather than with urllib's
    # HTTPDigestAuthHandler: Monero ties each challenge's nonce to the TCP connection that got
    # it, so the answer has to go over the same kept-alive connection, and urllib opens a new
    # connection for every request.

    @staticmethod
    def _parse_challenges(headers):
        out = []
        for value in headers.get_all("WWW-Authenticate") or []:
            scheme, _, rest = value.partition(" ")
            if scheme.lower() != "digest":
                continue
            out.append({k.lower(): v1 or v2 for k, v1, v2 in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', rest)})
        # prefer plain MD5; MD5-sess only when it's all there is
        out.sort(key=lambda c: c.get("algorithm", "MD5").upper() != "MD5")
        return out

    def _authorization(self, path):
        c = self._challenge
        algorithm = c.get("algorithm", "MD5").upper()
        if algorithm not in ("MD5", "MD5-SESS"):
            raise RpcError(f"{self.base}: unsupported digest algorithm {algorithm}")
        h = lambda text: hashlib.md5(text.encode()).hexdigest()  # noqa: E731
        self._nc += 1
        nc = f"{self._nc:08x}"
        cnonce = os.urandom(8).hex()
        ha1 = h(f"{self.user}:{c.get('realm', '')}:{self.password}")
        if algorithm == "MD5-SESS":
            ha1 = h(f"{ha1}:{c['nonce']}:{cnonce}")
        ha2 = h(f"POST:{path}")
        nonce, realm = c["nonce"], c.get("realm", "")
        fields = [f'username="{self.user}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{path}"',
                  f"algorithm={c.get('algorithm', 'MD5')}"]
        if "auth" in c.get("qop", "").split(","):
            response = h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
            fields += ["qop=auth", f"nc={nc}", f'cnonce="{cnonce}"', f'response="{response}"']
        else:
            response = h(f"{ha1}:{nonce}:{ha2}")
            fields.append(f'response="{response}"')
        if "opaque" in c:
            opaque = c["opaque"]
            fields.append(f'opaque="{opaque}"')
        return "Digest " + ", ".join(fields)

    def _post(self, path, payload):
        body = json.dumps(payload).encode()
        refused = False
        for _attempt in range(4):
            headers = {"Content-Type": "application/json"}
            if self.login and self._challenge:
                headers["Authorization"] = self._authorization(path)
            try:
                conn = self._connection()
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
            except (http.client.HTTPException, OSError) as e:
                self.close()
                if isinstance(e, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)) and _attempt == 0:
                    continue  # a kept-alive connection the server had closed
                raise RpcError(f"can't reach {self.base}: {e}") from None
            if resp.getheader("Connection", "").lower() == "close":
                self.close()
            if resp.status == 401:
                challenges = self._parse_challenges(resp.headers)
                if not (self.login and challenges):
                    raise RpcError(f"{self.base}: login required")
                stale = challenges[0].get("stale", "").lower() == "true"
                if self._challenge and not stale:
                    if refused:
                        raise RpcError(f"{self.base}: login refused")
                    refused = True
                self._challenge, self._nc = challenges[0], 0
                continue
            if resp.status != 200:
                raise RpcError(f"{self.base}{path}: HTTP {resp.status}")
            try:
                return json.loads(data)
            except ValueError:
                raise RpcError(f"{self.base}{path}: not a JSON reply") from None
        raise RpcError(f"{self.base}: login refused")

    def call(self, method, **params):
        """JSON-RPC 2.0 on /json_rpc."""
        self._id += 1
        reply = self._post("/json_rpc", {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        if "error" in reply:
            raise RpcError(f"{method}: {reply['error'].get('message')}")
        return reply.get("result", {})

    def get(self, path, **params):
        """A plain JSON endpoint such as /get_info."""
        reply = self._post(path, params)
        status = reply.get("status")
        if status not in (None, "OK"):
            raise RpcError(f"{path}: {status}")
        return reply
