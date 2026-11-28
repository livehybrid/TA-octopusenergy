"""A minimal threaded SOCKS4/4a/5 server for host-side unit tests.

Records each CONNECT it relays (version, target host as the client sent it,
port, user) so a test can see what the client asked for. Optional RFC 1929
user name/password for SOCKS5. The real-proxy end-to-end tests use Dante in
docker (tests/test_socks.py); this one only serves tests/test_octopus_proxy.py.
"""
from __future__ import annotations

import socket
import socketserver
import struct
import threading


class _Handler(socketserver.BaseRequestHandler):
    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.request.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("client closed")
            buf += chunk
        return buf

    def _read_until_nul(self):
        out = b""
        while True:
            c = self._read(1)
            if c == b"\0":
                return out
            out += c

    def handle(self):
        srv = self.server
        version = self._read(1)[0]
        if version == 5:
            target, user = self._socks5()
        elif version == 4:
            target, user = self._socks4()
        else:
            return
        if target is None:
            return
        host, port = target
        try:
            upstream = socket.create_connection((host, port), timeout=10)
        except OSError:
            self._reply_fail(version)
            return
        self._reply_ok(version)
        srv.log.append({"version": version, "host": host, "port": port, "user": user})
        self._pipe(upstream)

    def _socks5(self):
        srv = self.server
        n = self._read(1)[0]
        methods = self._read(n)
        user = None
        if srv.auth:
            if 2 not in methods:
                self.request.sendall(b"\x05\xff")
                srv.refused.append("no-auth-offered")
                return None, None
            self.request.sendall(b"\x05\x02")
            self._read(1)
            ulen = self._read(1)[0]
            user = self._read(ulen).decode()
            plen = self._read(1)[0]
            password = self._read(plen).decode()
            if (user, password) != srv.auth:
                self.request.sendall(b"\x01\x01")
                srv.refused.append("bad-credentials:" + user)
                return None, None
            self.request.sendall(b"\x01\x00")
        else:
            self.request.sendall(b"\x05\x00")
        _, cmd, _, atyp = self._read(4)
        if atyp == 1:
            host = socket.inet_ntoa(self._read(4))
        elif atyp == 3:
            host = self._read(self._read(1)[0]).decode()
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, self._read(16))
        else:
            return None, None
        port = struct.unpack(">H", self._read(2))[0]
        if cmd != 1:
            return None, None
        return (host, port), user

    def _socks4(self):
        cmd = self._read(1)[0]
        port = struct.unpack(">H", self._read(2))[0]
        ip = self._read(4)
        user = self._read_until_nul().decode() or None
        if ip[:3] == b"\0\0\0" and ip[3] != 0:
            host = self._read_until_nul().decode()  # SOCKS4a
        else:
            host = socket.inet_ntoa(ip)
        if cmd != 1 or self.server.auth:
            self.request.sendall(b"\x00\x5b" + b"\0" * 6)
            return None, None
        return (host, port), user

    def _reply_ok(self, version):
        if version == 5:
            self.request.sendall(b"\x05\x00\x00\x01" + b"\0" * 6)
        else:
            self.request.sendall(b"\x00\x5a" + b"\0" * 6)

    def _reply_fail(self, version):
        if version == 5:
            self.request.sendall(b"\x05\x05\x00\x01" + b"\0" * 6)
        else:
            self.request.sendall(b"\x00\x5b" + b"\0" * 6)

    def _pipe(self, upstream):
        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for s in (src, dst):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        t = threading.Thread(target=pump, args=(upstream, self.request), daemon=True)
        t.start()
        pump(self.request, upstream)
        t.join(10)
        upstream.close()


class SocksServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, auth=None):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.auth = auth
        self.log = []
        self.refused = []
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()
