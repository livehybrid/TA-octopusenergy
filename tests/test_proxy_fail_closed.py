"""
A proxy that is enabled but unusable, or settings that cannot be read, stop the
collectors and the Meter dropdown's handler with a clear error. Nothing is
sent: not direct to the API, not to the proxy.

Only a proxy that is explicitly not enabled (Enable unticked, or the stanza as
the add-on ships it) may go direct. splunktaucclib's get_proxy() returns {}
for "off" and for "not found" alike, so the old code went direct whenever it
could not see the settings (a [proxy] stanza with disabled = 1 is skipped and
read as "no proxy"); the other cases below used to fail with errors that did
not say what was wrong with the proxy.

Phases, one after the other (the proxy settings are global). The [proxy]
stanza is written through the conf endpoint, as a hand edit or a deployment
tool would write it, because the Proxy tab's own form would refuse some of
these:
  no_host           Enable on, port set, no host
  unknown_type      Enable on, a working proxy, type "ftp"
  half_credentials  Enable on, the auth proxy, a user name and no password
  stanza_disabled   Enable on, a working proxy, and the stanza disabled, so
                    splunktaucclib cannot see the settings at all
  as_shipped        every field as default/ta_octopusenergy_settings.conf ships
                    it (never configured): goes direct and collects. This is
                    also the positive control for the "no request" readers.
In each phase the Meter dropdown's handler is asked for meters, then an
agile_rates input (REST, its own rate code) and an intelligent_octopus input
(GraphQL) run once.

What happened is read from places the add-on never consults: the mock's
request log (address each request came from), the proxy's access log
(`docker logs`) and splunkd's _internal index for the add-on's log lines.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
import urllib.request

import pytest

from conftest import CONTAINER

_mgmt_host = urllib.parse.urlparse(
    os.environ.get("SPLUNK_MGMT_URL", "https://127.0.0.1:8089")).hostname or "127.0.0.1"
pytestmark = pytest.mark.skipif(
    _mgmt_host not in ("127.0.0.1", "localhost", "::1"),
    reason="the proxy and mock run beside a local docker Splunk (CI covers this tier)",
)

APP = "TA-octopusenergy"
NS = f"/servicesNS/nobody/{APP}"
SETTINGS = f"{NS}/ta_octopusenergy_settings/proxy"
SETTINGS_CONF = f"{NS}/configs/conf-ta_octopusenergy_settings/proxy"
ACCOUNT = "octofailclosed"
INDEX = "main"
PROXY_CONTAINER = os.environ.get("PROXY_CONTAINER", "ta_octopusenergy_proxy")
MOCK = "http://127.0.0.1:8080"
REFUSED = "Proxy settings unusable"

AS_SHIPPED = {"proxy_enabled": "", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
              "proxy_username": "", "proxy_password": "", "proxy_rdns": ""}


def _on(**kw):
    return {**AS_SHIPPED, "proxy_enabled": "1", "proxy_url": "proxy", "proxy_port": "3128", **kw}


# name -> (stanza, reason the add-on must give; None = must collect)
PHASES = {
    "no_host": (_on(proxy_url=""), "has no host"),
    "unknown_type": (_on(proxy_type="ftp"), "is not supported"),
    "half_credentials": (_on(proxy_port="3129", proxy_username="e2euser"), "user name but no password"),
    "stanza_disabled": (_on(), "cannot read the proxy settings"),
    "as_shipped": (dict(AS_SHIPPED), None),
}
REFUSING = [name for name, (_, reason) in PHASES.items() if reason]


def _ip(container):
    out = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", container],
        capture_output=True, text=True, timeout=30)
    ips = out.stdout.split()
    assert out.returncode == 0 and ips, f"no address for {container}: {out.stderr}"
    return ips[0]


def proxy_log():
    """Every PROXYLOG line the proxy has written, parsed to dicts, in order."""
    out = subprocess.run(["docker", "logs", PROXY_CONTAINER], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, f"docker logs {PROXY_CONTAINER}: {out.stderr[-300:]}"
    rows = []
    for line in (out.stdout + "\n" + out.stderr).splitlines():
        if line.startswith("PROXYLOG "):
            rows.append(dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv))
    return rows


def mock_requests():
    with urllib.request.urlopen(MOCK + "/_mock/requests", timeout=30) as r:
        return json.load(r)


def _wait(cond, timeout, step=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


def _write_stanza(splunk, stanza):
    st, body = splunk.request("POST", SETTINGS_CONF, data=stanza)
    assert st == 200, f"write [proxy] -> {st}: {body[:400]}"


def _search(splunk, source, sourcetype):
    return splunk.search(f'search index={INDEX} source="{source}" sourcetype="{sourcetype}" | head 5',
                         earliest="-3d", latest="+3d")


def _refusals(splunk, reason):
    """The refusal lines carrying this phase's reason, by collector."""
    hits = splunk.search(f'search index=_internal earliest=-30m "{REFUSED}" '
                         '(source=*agile_rates* OR source=*intelligent_octopus*) | table _raw source',
                         earliest="-30m", count=200)
    out = {"agile_rates": [], "intelligent_octopus": []}
    for h in hits:
        if reason in h.get("_raw", ""):
            for kind in out:
                if kind in h.get("source", ""):
                    out[kind].append(h["_raw"][:300])
    return out


def _messages(body):
    """A REST error's message texts, JSON-decoded (so quoting does not matter)."""
    try:
        doc = json.loads(body)
    except ValueError:
        return body
    texts = [m.get("text", "") for m in doc.get("messages", []) or []]
    return "\n".join(texts) or body


def _run_phase(splunk, name):
    stanza, reason = PHASES[name]
    _write_stanza(splunk, stanza)
    if name == "stanza_disabled":
        st, body = splunk.request("POST", f"{SETTINGS_CONF}/disable")
        assert st == 200, f"disable [proxy] -> {st}: {body[:300]}"
    log_from = len(proxy_log())
    started = time.time()
    rate = f"AGILE-FC{name.upper().replace('_', '')}"
    agile, io = f"fc_agile_{name}", f"fc_io_{name}"
    out = {"rate": rate, "agile": f"agile_rates://{agile}", "io": f"intelligent_octopus://{io}"}

    st, body = splunk.request("GET", f"{NS}/ta_octopusenergy_account_info",
                              params={"account": ACCOUNT, "output_mode": "json"})
    out["dropdown"] = {"status": st, "body": _messages(body)[:3000],
                       "mock": [r for r in mock_requests() if r["at"] >= started]}

    inputs = [("agile_rates", {"name": agile, "account": ACCOUNT, "rate_code": rate,
                               "index": INDEX, "interval": "3600"}),
              ("intelligent_octopus", {"name": io, "account": ACCOUNT, "index": INDEX, "interval": "3600"})]
    try:
        for kind, data in inputs:
            st, body = splunk.request("POST", f"{NS}/data/inputs/{kind}", data=data)
            assert st in (200, 201), f"create {kind}/{data['name']} -> {st}: {body[:300]}"
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/enable")
        agile_events = lambda: _search(splunk, out["agile"], "octopusenergy:agile_rates")
        io_events = lambda: _search(splunk, out["io"], "octopusenergy:io:planneddispatch")
        if reason:
            _wait(lambda: all(_refusals(splunk, reason).values()) or agile_events(), 180)
        else:
            _wait(lambda: agile_events() and io_events(), 240)
        time.sleep(15)  # anything the runs still had to send
        out["agile_events"], out["io_events"] = agile_events(), io_events()
        out["refusals"] = _refusals(splunk, reason) if reason else {}
    finally:
        for kind, data in inputs:
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
            splunk.request("DELETE", f"{NS}/data/inputs/{kind}/{data['name']}")
        if name == "stanza_disabled":
            splunk.request("POST", f"{SETTINGS_CONF}/enable")
    out["log"] = [r for r in proxy_log()[log_from:] if "mock:8080" in r.get("url", "")]
    reqs = [r for r in mock_requests() if r["at"] >= started]
    out["mock_agile"] = [r for r in reqs if rate in (r.get("path") or "")]
    out["mock_graphql"] = [r for r in reqs if r.get("op")]
    return out


@pytest.fixture(scope="module")
def phases(splunk):
    st, body = splunk.request("POST", f"{NS}/ta_octopusenergy_account",
                              data={"name": ACCOUNT, "account_password": "mock-password-ignored"})
    assert st in (200, 201, 409), f"create account -> {st}: {body[:300]}"
    try:
        yield {"ips": {"splunk": _ip(CONTAINER)}, **{name: _run_phase(splunk, name) for name in PHASES}}
    finally:
        splunk.request("POST", f"{SETTINGS_CONF}/enable")
        _write_stanza(splunk, AS_SHIPPED)
        splunk.request("POST", SETTINGS, params={"output_mode": "json"},
                       data={"proxy_enabled": "0", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
                             "proxy_username": "", "proxy_password": "", "proxy_rdns": "0"})
        splunk.request("DELETE", f"{NS}/ta_octopusenergy_account/{ACCOUNT}")


def _diag(p, splunk=None):
    lines = [(r.get("port"), r.get("status"), r.get("method"), r.get("url")) for r in p["log"][:8]]
    agile = [(r.get("client"), r.get("path", "")[:60]) for r in p["mock_agile"][:5]]
    gql = [(r.get("client"), r.get("op")) for r in p["mock_graphql"][:8]]
    text = (f"\nproxy log lines for the mock: {lines}\nmock agile requests (client, path): {agile}"
            f"\nmock GraphQL requests (client, op): {gql}\nrefusal lines: {p.get('refusals')}"
            f"\nMeter dropdown -> {p['dropdown']['status']}: {p['dropdown']['body'][:500]}")
    if splunk is not None:
        rows = splunk.search(
            "search index=_internal earliest=-20m (source=*agile_rates* OR source=*intelligent_octopus*) "
            "(proxy OR Proxy OR error OR ERROR) | head 20 | table _raw", earliest="-20m", count=20)
        text += "\ncollector log:\n" + "\n".join("  " + r.get("_raw", "")[:300] for r in rows)
    return text


@pytest.mark.parametrize("name", REFUSING)
def test_no_request_reaches_the_api_or_the_proxy(phases, name):
    p = phases[name]
    sent = p["mock_agile"] + p["mock_graphql"]
    assert not sent, (f"{len(sent)} requests reached the mock (from {sorted({r.get('client') for r in sent})}; "
                      f"Splunk is {phases['ips']['splunk']})" + _diag(p))
    assert not p["log"], "a collector contacted the proxy although it refused to use it" + _diag(p)
    assert not p["agile_events"] and not p["io_events"], "events were indexed" + _diag(p)


@pytest.mark.parametrize("name", REFUSING)
def test_refusal_is_logged_by_each_collector(phases, splunk, name):
    # Also the proof that both inputs ran at all in this phase.
    p = phases[name]
    missing = [kind for kind, hits in p["refusals"].items() if not hits]
    assert not missing, (f"no '{REFUSED}: ...{PHASES[name][1]}' line from {missing}" + _diag(p, splunk))


@pytest.mark.parametrize("name", REFUSING)
def test_meter_dropdown_refuses_with_the_reason(phases, name):
    p = phases[name]
    d = p["dropdown"]
    assert d["status"] != 200 and REFUSED in d["body"] and PHASES[name][1] in d["body"], (
        "the Meter dropdown's handler did not report the refusal" + _diag(p))
    assert not d["mock"], f"the handler sent {len(d['mock'])} requests" + _diag(p)


def test_never_configured_goes_direct(phases, splunk):
    p = phases["as_shipped"]
    assert p["agile_events"] and p["io_events"], "the as-shipped phase collected nothing" + _diag(p, splunk)
    assert p["mock_agile"] and p["mock_graphql"], "the mock saw nothing in the as-shipped phase" + _diag(p)
    clients = {r.get("client") for r in p["mock_agile"] + p["mock_graphql"]}
    assert clients == {phases["ips"]["splunk"]}, f"expected every request direct from Splunk, got {clients}"
    assert p["dropdown"]["status"] == 200 and "MOCKELEC01" in p["dropdown"]["body"], _diag(p)
