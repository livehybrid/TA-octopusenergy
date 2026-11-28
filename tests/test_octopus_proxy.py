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

from octopus_proxy import ProxySettingsError, get_proxy_uri, proxy_uri  # noqa: E402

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


ON = {"proxy_enabled": "1", "proxy_type": "http", "proxy_url": "proxy.corp.example", "proxy_port": "3128",
      "proxy_username": "", "proxy_password": "", "proxy_rdns": ""}
# The stanza exactly as ucc-gen writes it to default/ta_octopusenergy_settings.conf.
AS_SHIPPED = {"proxy_enabled": "", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
              "proxy_username": "", "proxy_password": "", "proxy_rdns": ""}


@pytest.mark.parametrize("enabled", ["", "0", "false", "False", "no", "off", False, None])
def test_explicitly_off_means_no_proxy(enabled):
    # Host and port still filled in, as after unticking Enable on the tab.
    assert proxy_uri({**ON, "proxy_enabled": enabled}) is None


def test_never_configured_means_no_proxy():
    assert proxy_uri(AS_SHIPPED) is None


@pytest.mark.parametrize("settings,reason", [
    (None, "no proxy settings"),
    ({}, "no host"),  # no proxy_enabled counts as enabled
    ({**ON, "proxy_url": ""}, "no host"),
    ({**ON, "proxy_url": "  "}, "no host"),
    ({**ON, "proxy_url": "http://proxy"}, "not a host"),
    ({**ON, "proxy_url": "user@proxy"}, "not a host"),
    ({**ON, "proxy_port": ""}, "no port"),
    ({**ON, "proxy_port": "abc"}, "1 to 65535"),
    ({**ON, "proxy_port": "0"}, "1 to 65535"),
    ({**ON, "proxy_port": "65536"}, "1 to 65535"),
    ({**ON, "proxy_type": "ftp"}, "'ftp' is not supported"),
    ({**ON, "proxy_username": "u"}, "user name but no password"),
    ({**ON, "proxy_password": "p"}, "password but no user name"),
    ({**ON, "proxy_enabled": "maybe"}, "neither on nor off"),
])
def test_enabled_but_unusable_refuses(settings, reason):
    with pytest.raises(ProxySettingsError) as e:
        proxy_uri(settings)
    assert reason in str(e.value) and "Proxy settings unusable" in str(e.value)


class _SetupUtil:
    def __init__(self, result):
        self.result = result

    def _parse_conf(self, key):
        assert key == "proxy_settings"
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _Helper:
    def __init__(self, result):
        self.setup_util = _SetupUtil(result)
        self.errors = []

    def log_error(self, msg):
        self.errors.append(msg)


def test_reader_returns_the_stanza_with_enable_as_read():
    # splunktaucclib turns proxy_enabled into a bool; off must stay "no proxy".
    helper = _Helper({**ON, "proxy_enabled": False})
    assert get_proxy_uri(helper) is None and helper.errors == []
    helper = _Helper(dict(ON))
    assert get_proxy_uri(helper) == "http://proxy.corp.example:3128" and helper.errors == []


@pytest.mark.parametrize("result,reason", [
    # None: splunktaucclib found no globalConfig.json or skipped a disabled
    # [proxy] stanza. get_proxy() turns both into {}, which used to mean direct.
    (None, "cannot read the proxy settings"),
    (OSError("splunkd returned 503"), "cannot read the proxy settings"),
    ({**ON, "proxy_url": ""}, "no host"),
])
def test_refusals_are_logged_by_the_helper_then_raised(result, reason):
    helper = _Helper(result)
    with pytest.raises(ProxySettingsError):
        get_proxy_uri(helper)
    assert len(helper.errors) == 1 and reason in helper.errors[0], helper.errors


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
