"""
The SOCKS types on the Proxy tab carry the collectors' API calls through a real
SOCKS server.

docker-compose.yml runs Dante (docker/socks) beside Splunk and the mock Kraken
with three listeners: 1080 SOCKS5, 1081 SOCKS5 with user name and password,
1082 SOCKS4. Each accepts only its own protocol version, so getting through
one proves which version the collector spoke. The proxy is set through the
add-on's UCC settings handler, as the Proxy tab saves it.

Phases, one after the other (the proxy and the API base are global):
  socks5_open     socks5 on 1080; agile_rates, intelligent_octopus and the
                  Meter dropdown's handler
  socks5h_auth    socks5 with "Remote DNS resolution", 1081 with user name and
                  password. The API base is http://mock-socks-only:8080, a name
                  only the SOCKS container can resolve, so this works only if
                  the proxy did the lookup (socks5h).
  socks4_open     socks4 on 1082
  wrong_password  socks5 on 1081 with a bad password: nothing may reach the
                  mock, by the proxy or around it.

What a request did is read from two places the add-on never consults: Dante's
own log (`docker logs`, SOCKSLOG lines: listener, client, destination, user)
and the address the mock recorded each request coming from.

Dante 1.4.3 has no SOCKS4a, so socks4 with remote DNS is proved by
tests/test_octopus_proxy.py against a local server instead.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

import pytest

from conftest import CONTAINER, docker_exec
from test_proxy import (ACCOUNT, MOCK_FROM_SPLUNK, NS, _ip, _search, _set_proxy, _wait, mock_requests,
                        pytestmark)  # noqa: F401 (pytestmark: same local-docker-only skip)

SOCKS_CONTAINER = os.environ.get("SOCKS_CONTAINER", "ta_octopusenergy_socks")
MOCK_CONTAINER = os.environ.get("MOCK_CONTAINER", "ta_octopusenergy_mock")
SOCKS_HOST = "socks"
OPEN5, AUTH5, OPEN4 = "1080", "1081", "1082"
LISTENER = {OPEN5: "open5", AUTH5: "auth5", OPEN4: "open4"}
# Matches docker/socks/Dockerfile. '@' and ':' must survive the proxy URL.
SOCKS_USER, SOCKS_PASSWORD = "e2euser", "e2e-p@ss:word"
SOCKS_ONLY = "mock-socks-only"
API_BASE_FILE = "/opt/splunk/etc/apps/TA-octopusenergy/local/octopus_api_base"


def _socks(ptype, port, rdns=False, user="", password=""):
    return {"proxy_enabled": "1", "proxy_type": ptype, "proxy_url": SOCKS_HOST, "proxy_port": port,
            "proxy_username": user, "proxy_password": password, "proxy_rdns": "1" if rdns else "0"}


# name -> (proxy settings, API base the collectors use)
PHASES = {
    "socks5_open": (_socks("socks5", OPEN5), MOCK_FROM_SPLUNK),
    "socks5h_auth": (_socks("socks5", AUTH5, True, SOCKS_USER, SOCKS_PASSWORD), f"http://{SOCKS_ONLY}:8080"),
    "socks4_open": (_socks("socks4", OPEN4), MOCK_FROM_SPLUNK),
    "wrong_password": (_socks("socks5", AUTH5, False, SOCKS_USER, "not-the-password"), MOCK_FROM_SPLUNK),
}

# Dante: "pass(1): tcp/connect [: [username%USER@]CLIENT.PORT INTERNAL.PORT -> EXTERNAL.PORT DEST.PORT"
_LINE = re.compile(r"^SOCKSLOG listener=(?P<listener>\S+) .*?: info: (?P<verdict>pass|block)\(\d+\): "
                   r"tcp/connect \[: (?:\S+?%(?P<user>[^@\s]+)@)?(?P<client>\d+\.\d+\.\d+\.\d+)\.\d+ "
                   r"\S+ -> \S+ (?P<dest>\d+\.\d+\.\d+\.\d+)\.(?P<dport>\d+)")


def socks_log():
    """(parsed session-start lines, every SOCKSLOG line) from Dante, in order."""
    out = subprocess.run(["docker", "logs", SOCKS_CONTAINER], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, f"docker logs {SOCKS_CONTAINER}: {out.stderr[-300:]}"
    raw = [ln for ln in (out.stdout + "\n" + out.stderr).splitlines() if ln.startswith("SOCKSLOG ")]
    rows = [m.groupdict() for m in map(_LINE.match, raw) if m]
    return rows, raw


def _through_socks(url, proxy, user=None):
    """curl from the Splunk container through the SOCKS server; the HTTP code ('000' = failed)."""
    cmd = ["curl", "-s", "-m", "20", "-o", "/dev/null", "-w", "%{http_code}", "-x", proxy]
    if user:
        cmd += ["-U", user]
    rc, out, err = docker_exec(*cmd, url, timeout=60)
    return out.strip() or "000"


def _api_base(url):
    rc, out, err = docker_exec("sh", "-c", f"printf '%s\\n' '{url}' > {API_BASE_FILE}", timeout=30)
    assert rc == 0, f"could not set the API base to {url}: {err}"


def _run_phase(splunk, name):
    proxy, base = PHASES[name]
    _set_proxy(splunk, proxy)
    _api_base(base)
    rows_from, raw_from = (len(x) for x in socks_log())
    started = time.time()
    rate = f"AGILE-SX{name.upper().replace('_', '')}"
    agile, io = f"sx_agile_{name}", f"sx_io_{name}"
    out = {"rate": rate, "agile": f"agile_rates://{agile}", "io": f"intelligent_octopus://{io}", "base": base}

    if name == "socks5_open":
        st, body = splunk.request("GET", f"{NS}/ta_octopusenergy_account_info",
                                  params={"account": ACCOUNT, "output_mode": "json"})
        meters = [e["name"] for e in json.loads(body).get("entry", [])] if st == 200 else body[:300]
        out["dropdown"] = (st, meters)
        out["dropdown_socks"] = socks_log()[0][rows_from:]
        out["dropdown_mock"] = [r for r in mock_requests() if r["at"] >= started and r.get("op")]

    inputs = [("agile_rates", {"name": agile, "account": ACCOUNT, "rate_code": rate,
                               "index": "main", "interval": "3600"})]
    if name != "wrong_password":
        inputs.append(("intelligent_octopus", {"name": io, "account": ACCOUNT, "index": "main",
                                               "interval": "3600"}))
    try:
        for kind, data in inputs:
            st, body = splunk.request("POST", f"{NS}/data/inputs/{kind}", data=data)
            assert st in (200, 201), f"create {kind}/{data['name']} -> {st}: {body[:300]}"
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/enable")
        if name == "wrong_password":
            # Wait for the collector to try the proxy, then give a direct
            # request time to land if one were going to.
            _wait(lambda: len(socks_log()[1]) > raw_from, 180, 5)
            time.sleep(30)
            out["agile_events"] = _search(splunk, out["agile"], "octopusenergy:agile_rates")
            out["io_events"] = None
        else:
            out["agile_events"] = _wait(lambda: _search(splunk, out["agile"], "octopusenergy:agile_rates"),
                                        240, 10)
            out["io_events"] = _wait(lambda: _search(splunk, out["io"], "octopusenergy:io:planneddispatch"),
                                     180, 10)
            time.sleep(5)
    finally:
        for kind, data in inputs:
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
            splunk.request("DELETE", f"{NS}/data/inputs/{kind}/{data['name']}")
    rows, raw = socks_log()
    out["socks"], out["raw"] = rows[rows_from:], raw[raw_from:]
    reqs = [r for r in mock_requests() if r["at"] >= started]
    out["mock_agile"] = [r for r in reqs if rate in (r.get("path") or "")]
    out["mock_graphql"] = [r for r in reqs if r.get("op")]
    return out


@pytest.fixture(scope="module")
def phases(splunk):
    st, body = splunk.request("POST", f"{NS}/ta_octopusenergy_account",
                              data={"name": ACCOUNT, "account_password": "mock-password-ignored"})
    assert st in (200, 201, 409), f"create account -> {st}: {body[:300]}"
    ips = {"socks": _ip(SOCKS_CONTAINER), "splunk": _ip(CONTAINER), "mock": _ip(MOCK_CONTAINER)}
    try:
        yield {"ips": ips, **{name: _run_phase(splunk, name) for name in PHASES}}
    finally:
        _set_proxy(splunk, {"proxy_enabled": "0", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
                            "proxy_username": "", "proxy_password": "", "proxy_rdns": "0"})
        _api_base(MOCK_FROM_SPLUNK)
        splunk.request("DELETE", f"{NS}/ta_octopusenergy_account/{ACCOUNT}")


def _diag(phase, splunk=None):
    agile = [(r.get("client"), r.get("path", "")[:60]) for r in phase["mock_agile"][:5]]
    gql = [(r.get("client"), r.get("op")) for r in phase["mock_graphql"][:8]]
    text = (f"\nAPI base {phase['base']}\nSOCKS log in this phase ({len(phase['raw'])} lines, last 15):\n"
            + "\n".join("  " + ln[:260] for ln in phase["raw"][-15:])
            + f"\nmock agile requests (client, path): {agile}\nmock GraphQL requests (client, op): {gql}")
    if splunk is not None:
        rows = splunk.search(
            "search index=_internal earliest=-20m (source=*agile_rates* OR source=*intelligent_octopus*) "
            "(proxy OR Proxy OR error OR ERROR OR rror OR SOCKS OR socks) | head 20 | table _raw",
            earliest="-20m", count=20)
        text += "\ncollector log:\n" + "\n".join("  " + r.get("_raw", "")[:300] for r in rows)
    return text


def _relayed(rows, ips, port):
    want_user = SOCKS_USER if port == AUTH5 else None
    return [r for r in rows if r["verdict"] == "pass" and r["listener"] == LISTENER[port]
            and r["client"] == ips["splunk"] and r["dest"] == ips["mock"] and r["dport"] == "8080"
            and r["user"] == want_user]


ENABLED = ["socks5_open", "socks5h_auth", "socks4_open"]


@pytest.mark.parametrize("name", ENABLED)
def test_agile_rates_go_through_the_socks_proxy(phases, splunk, name):
    p, ips = phases[name], phases["ips"]
    port = PHASES[name][0]["proxy_port"]
    assert p["agile_events"], f"{p['agile']} indexed nothing" + _diag(p, splunk)
    assert p["mock_agile"], "the mock never saw this input's rate code; the run did not happen" + _diag(p, splunk)
    assert _relayed(p["socks"], ips, port), (f"no session from Splunk {ips['splunk']} to the mock on the "
                                             f"{LISTENER[port]} listener" + _diag(p, splunk))
    direct = [r for r in p["mock_agile"] if r.get("client") != ips["socks"]]
    assert not direct, (f"{len(direct)} of {len(p['mock_agile'])} agile requests did not come from the SOCKS "
                        f"server {ips['socks']}: {sorted({r.get('client') for r in direct})}" + _diag(p))


@pytest.mark.parametrize("name", ENABLED)
def test_graphql_collector_goes_through_the_socks_proxy(phases, splunk, name):
    p, ips = phases[name], phases["ips"]
    port = PHASES[name][0]["proxy_port"]
    assert p["io_events"], f"{p['io']} indexed nothing" + _diag(p, splunk)
    ops = {r["op"] for r in p["mock_graphql"]}
    assert "plannedDispatches" in ops, f"the mock saw no dispatches query (ops {ops})" + _diag(p, splunk)
    assert _relayed(p["socks"], ips, port), f"no SOCKS session on {LISTENER[port]}" + _diag(p, splunk)
    direct = [r for r in p["mock_graphql"] if r.get("client") != ips["socks"]]
    assert not direct, (f"GraphQL ops did not come from the SOCKS server: "
                        f"{[(r.get('client'), r['op']) for r in direct]}" + _diag(p))


def test_meter_dropdown_handler_goes_through_the_socks_proxy(phases):
    p, ips = phases["socks5_open"], phases["ips"]
    st, body = p["dropdown"]
    assert st == 200 and any("MOCKELEC01" in m for m in body), f"Meter dropdown handler -> {st}: {body}"
    assert any(r["op"] == "GetAccountInfo" for r in p["dropdown_mock"]), p["dropdown_mock"]
    direct = [r for r in p["dropdown_mock"] if r.get("client") != ips["socks"]]
    assert not direct, f"the handler did not go through the SOCKS server: {direct}"
    assert _relayed(p["dropdown_socks"], ips, OPEN5), f"SOCKS log: {p['dropdown_socks']}"


def test_a_refused_socks_proxy_is_not_bypassed(phases, splunk):
    p = phases["wrong_password"]
    assert p["raw"], "the collector never contacted the SOCKS server, so this proves nothing" + _diag(p, splunk)
    assert not p["mock_agile"] and not p["agile_events"], (
        f"with the proxy refusing it, {len(p['mock_agile'])} agile requests still reached the mock"
        + _diag(p, splunk))


def test_remote_dns_name_is_only_resolvable_by_the_proxy():
    # Without this the socks5h phase could pass on a name Splunk resolves itself.
    rc, out, err = docker_exec("getent", "hosts", SOCKS_ONLY, timeout=30)
    assert rc != 0 and not out.strip(), f"Splunk resolves {SOCKS_ONLY}: {out!r}"
    assert _through_socks(f"http://{SOCKS_ONLY}:8080/_mock/health", f"socks5h://{SOCKS_HOST}:{OPEN5}") == "200"


def test_socks_listeners_enforce_auth_and_version():
    # Each listener refuses what it should, so getting through one means
    # something: no credentials, wrong ones, or the other SOCKS version.
    url = f"{MOCK_FROM_SPLUNK}/_mock/health"
    auth = f"socks5h://{SOCKS_HOST}:{AUTH5}"
    assert _through_socks(url, auth) == "000"
    assert _through_socks(url, auth, user=f"{SOCKS_USER}:wrong") == "000"
    assert _through_socks(url, auth, user=f"{SOCKS_USER}:{SOCKS_PASSWORD}") == "200"
    assert _through_socks(url, f"socks4://{SOCKS_HOST}:{OPEN5}") == "000"
    assert _through_socks(url, f"socks5://{SOCKS_HOST}:{OPEN4}") == "000"
    assert _through_socks(url, f"socks4://{SOCKS_HOST}:{OPEN4}") == "200"


def test_socks_log_check_can_see_a_session():
    # Positive control for the parser: a session that does go through Dante
    # from Splunk shows up to the same reader.
    ips = {"splunk": _ip(CONTAINER), "mock": _ip(MOCK_CONTAINER)}
    before = len(socks_log()[0])
    assert _through_socks(f"{MOCK_FROM_SPLUNK}/_mock/health", f"socks5://{SOCKS_HOST}:{OPEN5}") == "200"
    seen = _wait(lambda: [r for r in socks_log()[0][before:] if r["client"] == ips["splunk"]
                          and r["dest"] == ips["mock"] and r["listener"] == "open5"], 20, 2)
    assert seen, "the SOCKS log reader did not see a known session:\n" + "\n".join(socks_log()[1][-10:])


def test_collectors_load_pysocks_from_the_app():
    # requests needs PySocks for socks URLs; it ships in the app's lib/.
    app = "/opt/splunk/etc/apps/TA-octopusenergy"
    rc, out, err = docker_exec("sh", "-c", f"ls {app}/lib/socks.py {app}/lib/urllib3/contrib/socks.py", timeout=30)
    assert rc == 0, f"PySocks missing from the app: {err}"
