"""The Proxy tab's settings as the proxy URL requests takes.

Read with solnlib's conf_manager.get_proxy_dict (read_proxy_settings, the same
code as the AWS add-ons). Up to 1.1 the collectors used splunktaucclib's
BaseModInput._get_proxy_uri, which used the proxy type as the URL scheme as it
stood, ignored "Reverse DNS resolution" (a SOCKS proxy always resolved host
names on the Splunk host) and quoted credentials with quote_plus (a space in a
password became '+'). This builds the URL instead:

    http    http://host:port
    socks4  socks4://   (socks4a:// with remote DNS: the proxy resolves names)
    socks5  socks5://   (socks5h:// with remote DNS)

requests hands socks* URLs to urllib3.contrib.socks, which needs PySocks
(pinned in package/lib/requirements.txt). Credentials are percent-encoded and
requests decodes them before they reach the proxy. SOCKS4 has no password:
the user name is sent as the SOCKS4 user id.

Fails closed. The only way to get "no proxy" is a [proxy] stanza whose Enable
is explicitly off (unticked, or never ticked: the add-on ships the stanza with
proxy_enabled empty). Anything else that does not give a usable proxy (settings
that cannot be read, Enable on with no host or port, an invalid port, an
unknown type, half a set of credentials, an Enable value that is neither on nor
off) raises ProxySettingsError, and no request is sent at all. Going direct is
exactly what a network that only allows the proxy, or a user who turned the
proxy on, has ruled out.
"""
from __future__ import annotations

import logging
import urllib.parse

# Proxy tab type -> URL scheme, without and with remote DNS.
SCHEMES = {
    "http": ("http", "http"),
    "https": ("https", "https"),
    "socks4": ("socks4", "socks4a"),
    "socks5": ("socks5", "socks5h"),
}
SUPPORTED_TYPES = tuple(SCHEMES)
_ON = ("1", "true", "t", "yes", "y", "on")
_OFF = ("", "0", "false", "f", "no", "n", "off")


class ProxySettingsError(ValueError):
    """The proxy is, or may be, enabled but cannot be used: make no call at all."""

    def __init__(self, reason):
        super().__init__(
            "Proxy settings unusable: {}. Nothing is sent without the proxy; fix the Proxy tab, "
            "or untick Enable there to connect directly".format(reason))


def _is_true(value):
    return str(value).strip().lower() in _ON


def _enabled(settings):
    """proxy_enabled as True/False. A stanza without it counts as enabled, so
    the rest of it is checked in full."""
    if "proxy_enabled" not in settings:
        return True
    value = settings["proxy_enabled"]
    if isinstance(value, bool):
        return value
    text = "" if value is None else str(value).strip().lower()
    if text in _ON:
        return True
    if text in _OFF:
        return False
    raise ProxySettingsError("proxy_enabled = {!r} is neither on nor off".format(value))


def proxy_url(settings):
    """The proxy URL, or None only when the proxy is explicitly not enabled.

    `settings` is the [proxy] stanza (proxy_enabled, proxy_type, proxy_url,
    proxy_port, proxy_username, proxy_password, proxy_rdns).
    """
    if not isinstance(settings, dict):
        raise ProxySettingsError("no proxy settings were read")
    if not _enabled(settings):
        return None
    host = str(settings.get("proxy_url") or "").strip()
    if not host:
        raise ProxySettingsError("the proxy is enabled but has no host")
    if any(c.isspace() for c in host) or any(c in host for c in "/@?#"):
        raise ProxySettingsError("the proxy host {!r} is not a host name or address".format(host))
    port = str(settings.get("proxy_port") or "").strip()
    if not port:
        raise ProxySettingsError("the proxy is enabled but has no port")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ProxySettingsError("the proxy port {!r} is not a number from 1 to 65535".format(port))
    proxy_type = str(settings.get("proxy_type") or "http").strip().lower()
    if proxy_type not in SCHEMES:
        raise ProxySettingsError("proxy type {!r} is not supported (use {})".format(
            proxy_type, ", ".join(SUPPORTED_TYPES)))
    user = settings.get("proxy_username") or ""
    password = settings.get("proxy_password") or ""
    if bool(user) != bool(password):
        raise ProxySettingsError("the proxy has a {} but no {}; set both or neither".format(
            *(("user name", "password") if user else ("password", "user name"))))
    netloc = "{}:{}".format(host, port)
    if user:
        # requests decodes these before they reach the proxy.
        netloc = "{}:{}@{}".format(urllib.parse.quote(user, safe=""),
                                   urllib.parse.quote(password, safe=""), netloc)
    scheme = SCHEMES[proxy_type][1 if _is_true(settings.get("proxy_rdns")) else 0]
    return "{}://{}".format(scheme, netloc)


def read_proxy_settings(session_key, app, conf_name, logger=None):
    """The Proxy tab's [proxy] stanza, read with solnlib's conf_manager.get_proxy_dict.

    The password comes back decrypted and proxy_enabled is kept (get_proxy_dict
    drops only `disabled` and the eai keys), so proxy_url() can tell "off" from
    anything else. Every failure raises ProxySettingsError: get_proxy_dict
    raises ConfManagerException when the conf cannot be fetched (missing, an
    ACL that hides it, splunkd failing the request) and
    ConfStanzaNotExistException when the stanza cannot be read (missing, or a
    password placeholder with no stored secret). Neither means "never
    configured": the add-on ships [proxy] in default/ with Enable empty, which
    is what never configured looks like.

    No proxy_port / proxy_host arguments to get_proxy_dict: it would check them
    whatever Enable says, and the stanza as shipped (Enable and port empty)
    would then be refused instead of going direct. proxy_url() checks them
    once Enable is known.
    """
    from solnlib import conf_manager  # here, so host tests can import this module without solnlib

    try:
        settings = conf_manager.get_proxy_dict(
            logger or logging.getLogger(__name__), session_key, app, conf_name)
    except Exception as e:
        raise ProxySettingsError("cannot read the [proxy] stanza of {}.conf ({})".format(
            conf_name, _failure(e))) from e
    if not isinstance(settings, dict):
        raise ProxySettingsError("cannot read the [proxy] stanza of {}.conf (got {})".format(
            conf_name, type(settings).__name__))
    return settings


def _failure(e):
    """'Type: message' for a read failure, with the error get_proxy_dict
    replaced (it raises its own exception inside the handler, without `from`)."""
    text = "{}: {}".format(type(e).__name__, e)
    cause = e.__cause__ or e.__context__
    if cause is not None:
        text += " <- {}: {}".format(type(cause).__name__, cause)
    return text


def proxy_uri(settings):
    """The proxy URL for requests: None only when the proxy is explicitly off.
    Raises ProxySettingsError (see the module docstring)."""
    return proxy_url(settings)


def get_proxy_uri(helper):
    """The proxy URL for this add-on's collectors and the Meter dropdown's
    handler, None only when the proxy is explicitly off. A refusal is logged
    by the helper (helper.log_error), then raised, so nothing is sent.
    `helper` has session_key, appName, SETTINGS_CONF and logger."""
    try:
        return proxy_uri(read_proxy_settings(helper.session_key, helper.appName, helper.SETTINGS_CONF,
                                             helper.logger))
    except ProxySettingsError as e:
        helper.log_error(str(e))
        raise
