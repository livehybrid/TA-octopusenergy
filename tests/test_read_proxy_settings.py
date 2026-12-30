"""Reading the Proxy tab (solnlib's get_proxy_dict) and sending through it.

No Splunk. The solnlib, splunklib, requests and PyJWT used here are the copies
the build bundled (NEW_BUILD/lib: CI's untouched unpack of the shipped tarball,
default output/<app>/lib after a local ucc-gen build), so this runs the get_proxy_dict and the
requests the add-on ships. Only the conf transport is faked:
solnlib.conf_manager.ConfManager is replaced by a stub that answers or fails
the way splunkd does (no such conf, no such stanza, a password placeholder
with no stored secret, an HTTP error, no connection at all). get_proxy_dict
turns each of these into its own ConfManagerException or
ConfStanzaNotExistException; the add-on must turn every one into a refusal,
never into "no proxy".

Requests go to a local HTTP server that counts what it receives (it is also
the proxy, when one is configured, and then sees the absolute-form target), so
"nothing was sent" is read from a socket the add-on knows nothing about. Each
refusal has a positive control with the same stub, and a spy proves the read
went through get_proxy_dict.
"""
from __future__ import annotations

import datetime
import http.server
import importlib
import logging
import os
import sys
import tempfile
import threading

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
BIN = os.path.abspath(os.path.join(ROOT, "package", "bin"))
APP = "TA-octopusenergy"
CONF = "ta_octopusenergy_settings"
REALM = f"__REST_CREDENTIAL__#{APP}#configs/conf-{CONF}"
BUILD = os.path.abspath(os.environ.get("NEW_BUILD", os.path.join(ROOT, "output", APP)))
LIB = os.path.join(BUILD, "lib")
AS_SHIPPED = {"proxy_enabled": "", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
              "proxy_username": "", "proxy_password": "", "proxy_rdns": ""}
FAILURES = ["connect", "conf", "stanza", "decrypt", "http"]
CAUSES = {"connect": "ConnectionRefusedError", "conf": "Config file", "stanza": "does not exist",
          "decrypt": "CredentialNotExistException", "http": "splunkd returned 503"}
REFUSED = "Proxy settings unusable"


class _World:
    failure = None
    stanza = None
    realms = []
    calls = []


class _Counter(http.server.BaseHTTPRequestHandler):
    seen = []

    def _answer(self):
        _Counter.seen.append((self.command, self.path))
        body = b'{"data": {"plannedDispatches": [{"startDt": "s", "endDt": "e"}]}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Counter)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture(scope="module")
def mods():
    if not os.path.isdir(os.path.join(LIB, "solnlib")):
        if os.environ.get("CI"):
            pytest.fail(f"no bundled solnlib at {LIB}: set NEW_BUILD to the unpacked package")
        pytest.skip(f"no bundled solnlib at {LIB} (build the add-on first)")
    home = tempfile.mkdtemp(prefix="splunk_home_")
    os.makedirs(os.path.join(home, "var", "log", "splunk"))
    os.environ.setdefault("SPLUNK_HOME", home)
    sys.dont_write_bytecode = True  # never leave .pyc in the build or under package/bin
    sys.path[:0] = [os.path.join(BUILD, "bin"), LIB]
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "requests" or k.startswith("requests.")}
    api_base = os.environ.get("OCTOPUS_API_BASE")
    os.environ["OCTOPUS_API_BASE"] = "http://api.example.invalid"  # plain http, so the proxy sees the target
    try:
        # Log files go to a temporary directory (no Splunk to say where $SPLUNK_HOME is).
        importlib.import_module("solnlib.log").Logs.set_context(directory=os.path.join(home, "var", "log", "splunk"))
        yield {name: importlib.import_module(name) for name in (
            "solnlib.conf_manager", "solnlib.credentials", "octopus_proxy", "octopus_modinput")}
    finally:
        if api_base is None:
            os.environ.pop("OCTOPUS_API_BASE", None)
        else:
            os.environ["OCTOPUS_API_BASE"] = api_base
        for p in (os.path.join(BUILD, "bin"), LIB):
            sys.path.remove(p)
        for name in ("octopus_modinput", "octopus_proxy", "octopus_auth", "octopus_paging", "import_declare_test"):
            sys.modules.pop(name, None)
        for k in [k for k in sys.modules if k == "requests" or k.startswith("requests.")]:
            sys.modules.pop(k)
        sys.modules.update(saved)


@pytest.fixture(autouse=True)
def world(mods, monkeypatch):
    cm, creds = mods["solnlib.conf_manager"], mods["solnlib.credentials"]
    _World.failure, _World.stanza, _World.realms, _World.calls = None, dict(AS_SHIPPED), [], []
    _Counter.seen = []

    class ConfFile:
        def get(self, name, only_current_app=False):
            if _World.failure == "stanza":
                raise cm.ConfStanzaNotExistException(f"Stanza: {name} does not exist in {CONF}.conf")
            if _World.failure == "decrypt":
                raise creds.CredentialNotExistException(f"Failed to get password of realm={REALM}, user={name}.")
            return dict(_World.stanza)

    class ConfManager:
        def __init__(self, session_key, app, realm=None, **kw):
            if _World.failure == "connect":
                raise ConnectionRefusedError(111, "Connection refused")
            _World.realms.append((session_key, app, realm))

        def get_conf(self, name, refresh=False):
            assert name == CONF, name
            if _World.failure == "conf":
                raise cm.ConfManagerException(f"Config file: {name} does not exist.")
            if _World.failure == "http":
                raise OSError("splunkd returned 503")
            return ConfFile()

    monkeypatch.setattr(cm, "ConfManager", ConfManager)
    real = cm.get_proxy_dict

    def spy(*args, **kwargs):
        _World.calls.append((args[1:], kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(cm, "get_proxy_dict", spy)
    yield _World


def _octopus(mods):
    return mods["octopus_modinput"].OctopusInput("unit_test", "the-session-key")


def _refusals(caplog):
    return [r for r in caplog.records if REFUSED in r.getMessage()]


@pytest.mark.parametrize("failure", FAILURES)
def test_unreadable_settings_refuse_before_any_request(mods, world, server, caplog, failure):
    world.failure = failure
    octopus = _octopus(mods)
    with caplog.at_level(logging.INFO):
        for _ in range(2):  # a second request in the same run is refused too, and not logged again
            with pytest.raises(mods["octopus_proxy"].ProxySettingsError) as e:
                octopus.send(f"http://127.0.0.1:{server}/v1/x", "GET")
    assert "cannot read the [proxy] stanza" in str(e.value)
    assert world.calls, "the settings were not read through get_proxy_dict"
    assert _Counter.seen == [], f"requests were sent after a {failure} failure: {_Counter.seen}"
    assert len(_refusals(caplog)) == 1, [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("failure", FAILURES)
def test_read_failures_are_errors_not_no_proxy(mods, world, failure):
    world.failure = failure
    with pytest.raises(mods["octopus_proxy"].ProxySettingsError) as e:
        mods["octopus_proxy"].get_proxy_uri(_octopus(mods))
    # The underlying failure, which get_proxy_dict replaces with its own, is in the reason.
    assert CAUSES[failure] in str(e.value), str(e.value)


def test_enabled_but_unusable_refuses_before_any_request(mods, world, server):
    world.stanza = {**AS_SHIPPED, "proxy_enabled": "1", "proxy_port": "3128"}  # no host
    with pytest.raises(mods["octopus_proxy"].ProxySettingsError) as e:
        _octopus(mods).send(f"http://127.0.0.1:{server}/v1/x", "GET")
    assert "no host" in str(e.value)
    assert _Counter.seen == []


def test_never_configured_sends_direct(mods, world, server):
    # Positive control for the refusals above: the same stubs, readable settings.
    r = _octopus(mods).send(f"http://127.0.0.1:{server}/v1/x", "GET")
    assert r.status_code == 200 and _Counter.seen == [("GET", "/v1/x")], _Counter.seen


def test_enabled_proxy_carries_every_request(mods, world, server):
    # The counter is the proxy here: it gets the absolute-form target, for the
    # REST and the GraphQL paths alike.
    world.stanza = {**AS_SHIPPED, "proxy_enabled": "1", "proxy_url": "127.0.0.1", "proxy_port": str(server)}
    octopus = _octopus(mods)
    octopus.send("http://api.example.invalid/v1/products/X/", "GET")
    octopus.account_config = {"access_token": "t", "account_number": "A-1"}
    assert list(octopus.get_dispatches("planned")) == [{"startDt": "s", "endDt": "e"}]
    assert _Counter.seen == [("GET", "http://api.example.invalid/v1/products/X/"),
                             ("POST", f"{mods['octopus_modinput'].OCTOPUS_GRAPHQL_URL}")], _Counter.seen


def test_reads_through_get_proxy_dict_with_the_settings_realm(mods, world):
    mods["octopus_proxy"].get_proxy_uri(_octopus(mods))
    assert world.calls == [(("the-session-key", APP, CONF), {})], world.calls
    # The realm the Proxy tab's handler stores the password under, so it decrypts.
    assert world.realms == [("the-session-key", APP, REALM)], world.realms


def test_disabled_flag_and_eai_keys_dropped_enable_kept(mods, world):
    world.stanza = {**AS_SHIPPED, "proxy_enabled": "0", "disabled": "1", "eai:access": {"app": APP},
                    "eai:appName": APP, "eai:userName": "nobody"}
    got = mods["octopus_proxy"].read_proxy_settings("k", APP, CONF)
    assert got == {**AS_SHIPPED, "proxy_enabled": "0"}, got


@pytest.mark.parametrize("helper", ["get_dispatches", "get_live_usage"])
def test_graphql_helpers_raise_a_refusal_instead_of_swallowing_it(mods, world, server, caplog, helper):
    # They used to catch every exception and log a traceback per request.
    world.stanza = {**AS_SHIPPED, "proxy_enabled": "1", "proxy_port": "3128"}  # no host
    octopus = _octopus(mods)
    octopus.account_config = {"access_token": "t", "account_number": "A-1"}
    octopus.meter_mac = "00-11"
    now = datetime.datetime.now(datetime.timezone.utc)
    args = {"get_dispatches": {"type": "planned"},
            "get_live_usage": {"start_date": now - datetime.timedelta(hours=1), "end_date": now}}[helper]
    with caplog.at_level(logging.INFO), pytest.raises(mods["octopus_proxy"].ProxySettingsError):
        list(getattr(octopus, helper)(**args))
    assert _Counter.seen == []
    assert len(_refusals(caplog)) == 1 and not [r for r in caplog.records if r.exc_info], (
        [r.getMessage() for r in caplog.records])


def test_a_refused_run_logs_one_error_and_no_traceback(mods, world, caplog):
    world.stanza = {**AS_SHIPPED, "proxy_enabled": "1", "proxy_type": "ftp", "proxy_url": "p", "proxy_port": "1"}

    class Inputs:
        metadata = {"session_key": "the-session-key"}
        inputs = {"intelligent_octopus://one": {"account": "a", "index": "main"}}

    def collect(octopus, name, item, ew):
        octopus.account_config = {"access_token": "t", "account_number": "A-1"}
        for kind in ("planned", "completed"):
            list(octopus.get_dispatches(kind))

    with caplog.at_level(logging.INFO):
        mods["octopus_modinput"].run_inputs("unit_test", Inputs, None, collect)
    assert len(_refusals(caplog)) == 1, [r.getMessage() for r in caplog.records]
    assert not [r for r in caplog.records if r.exc_info], "a traceback was logged for a refusal"
