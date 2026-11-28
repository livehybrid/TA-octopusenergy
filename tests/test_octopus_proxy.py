"""octopus_proxy.proxy_uri: the Proxy tab as the proxy URL requests takes.

No Splunk. The mapping is checked, then each URL is used by requests (with
PySocks, as vendored in package/lib) against a local SOCKS server, so the
scheme, the remote DNS choice and the quoted credentials are shown to work
end to end. tests/test_socks.py proves the collectors use it, through Dante.
Dante has no SOCKS4a, so socks4 with remote DNS is proved only here.
"""
from __future__ import annotations

import http.server
import pathlib
import socket
import sys
import threading
import urllib.parse

import pytest

sys.dont_write_bytecode = True  # never leave .pyc under package/bin
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "package" / "bin"))

from octopus_proxy import proxy_uri  # noqa: E402

USER, PASSWORD = "e2euser", "e2e-p@ss:word"


def _settings(ptype, rdns=False, user="", password="", port="1080"):
    return {"proxy_url": "proxy.corp.example", "proxy_port": port, "proxy_type": ptype,
            "proxy_rdns": rdns, "proxy_username": user, "proxy_password": password}


@pytest.mark.parametrize("ptype,rdns,scheme", [("http", False, "http"), ("http", True, "http"),
                                               ("socks4", False, "socks4"), ("socks4", True, "socks4a"),
                                               ("socks5", False, "socks5"), ("socks5", True, "socks5h")])
def test_type_and_remote_dns_pick_the_scheme(ptype, rdns, scheme):
    parts = urllib.parse.urlsplit(proxy_uri(_settings(ptype, rdns)))
    assert (parts.scheme, parts.hostname, parts.port) == (scheme, "proxy.corp.example", 1080)


def test_credentials_are_percent_encoded_and_round_trip():
    parts = urllib.parse.urlsplit(proxy_uri(_settings("socks5", user="a b", password="x@y:z/%+")))
    assert (urllib.parse.unquote(parts.username), urllib.parse.unquote(parts.password)) == ("a b", "x@y:z/%+")


def test_off_or_incomplete_means_no_proxy():
    assert proxy_uri({}) is None and proxy_uri(None) is None
    assert proxy_uri({**_settings("socks5"), "proxy_enabled": "0"}) is None
    assert proxy_uri({**_settings("socks5"), "proxy_url": " "}) is None


def test_unknown_type_refuses_rather_than_going_direct():
    with pytest.raises(ValueError):
        proxy_uri(_settings("ftp"))


class _Ok(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class _DualStack(http.server.ThreadingHTTPServer):
    # "localhost" may resolve to ::1 or 127.0.0.1 depending on the host; take both.
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


@pytest.fixture
def upstream():
    srv = _DualStack(("::", 0), _Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


# Target "localhost": the SOCKS server's record shows who resolved it, the
# name itself (remote DNS) or an address (client side; SOCKS4 is IPv4 only).
LOCAL = ("127.0.0.1", "::1")


@pytest.mark.parametrize("ptype,rdns,auth,version,host", [
    ("socks5", False, False, 5, LOCAL), ("socks5", True, False, 5, ("localhost",)),
    ("socks5", True, True, 5, ("localhost",)), ("socks4", False, False, 4, ("127.0.0.1",)),
    ("socks4", True, False, 4, ("localhost",)),
])
def test_requests_uses_the_url_through_a_socks_server(upstream, ptype, rdns, auth, version, host):
    requests = pytest.importorskip("requests")
    pytest.importorskip("socks")
    from socks_server import SocksServer
    srv = SocksServer((USER, PASSWORD) if auth else None)
    try:
        url = proxy_uri(_settings(ptype, rdns, USER if auth else "", PASSWORD if auth else "", str(srv.port))
                        ).replace("proxy.corp.example", "127.0.0.1")
        r = requests.get(f"http://localhost:{upstream}/", proxies={"http": url, "https": url}, timeout=10)
        assert r.status_code == 200
        assert [(e["version"], e["host"] in host, e["user"]) for e in srv.log] == [(version, True, USER if auth else None)], srv.log
        assert not srv.refused
    finally:
        srv.close()
