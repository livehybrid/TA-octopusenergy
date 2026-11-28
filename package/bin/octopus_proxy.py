"""The Proxy tab's settings as the proxy URL requests takes.

splunktaucclib's BaseModInput._get_proxy_uri uses the proxy type as the URL
scheme as it stands and ignores "Reverse DNS resolution", so a SOCKS proxy
always resolved host names on the Splunk host, and it quotes credentials with
quote_plus (a space in a password became '+'). This builds the URL instead:

    http    http://host:port
    socks4  socks4://   (socks4a:// with remote DNS: the proxy resolves names)
    socks5  socks5://   (socks5h:// with remote DNS)

requests hands socks* URLs to urllib3.contrib.socks, which needs PySocks
(pinned in package/lib/requirements.txt). Credentials are percent-encoded and
requests decodes them before they reach the proxy. SOCKS4 has no password:
the user name is sent as the SOCKS4 user id.
"""
from __future__ import annotations

import urllib.parse

# Proxy tab type -> URL scheme, without and with remote DNS.
SCHEMES = {
    "http": ("http", "http"),
    "https": ("https", "https"),
    "socks4": ("socks4", "socks4a"),
    "socks5": ("socks5", "socks5h"),
}


def _is_true(value):
    return str(value).strip().lower() in ("1", "true", "t", "yes", "y")


def proxy_uri(settings):
    """The proxy URL for requests, or None for no proxy.

    `settings` is what BaseModInput.get_proxy() returns: {} when the proxy is
    off, otherwise proxy_url, proxy_port, proxy_type, proxy_username,
    proxy_password and proxy_rdns. An unknown type raises rather than
    calling the API without the proxy the user configured.
    """
    if not settings:
        return None
    if "proxy_enabled" in settings and not _is_true(settings.get("proxy_enabled")):
        return None
    host = (settings.get("proxy_url") or "").strip()
    if not host:
        return None
    proxy_type = (settings.get("proxy_type") or "http").strip().lower()
    if proxy_type not in SCHEMES:
        raise ValueError("Unsupported proxy type {!r}: use http, socks4 or socks5".format(proxy_type))
    scheme = SCHEMES[proxy_type][1 if _is_true(settings.get("proxy_rdns")) else 0]
    netloc = host
    port = str(settings.get("proxy_port") or "").strip()
    if port:
        netloc = "{}:{}".format(netloc, port)
    user = settings.get("proxy_username") or ""
    password = settings.get("proxy_password") or ""
    if user and password:
        netloc = "{}:{}@{}".format(urllib.parse.quote(user, safe=""), urllib.parse.quote(password, safe=""), netloc)
    return "{}://{}".format(scheme, netloc)
