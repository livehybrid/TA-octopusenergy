"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_):
CI runs it on its own, last, because it swaps the add-on under Splunk and
restarts it twice.

  1. Install the release tarball over the app directory (local/ and
     metadata/local.meta kept, as an upgrade keeps them: local/ also holds
     the harness's octopus_api_base pointing at the mock) and restart.
  2. With the released code: create an account and save the Proxy tab (auth
     proxy and its password, Enable unticked) through the release's own
     handlers, create an agile_rates and an intelligent_octopus input, and let
     each run once. That stores the account's password and token, the proxy
     password and the agile checkpoint exactly the way the release does.
  3. Install this build the same way and restart. Tick Enable on the Proxy
     tab's stanza (nothing else, so the stored password stays the release's)
     and let the same two inputs run again.

The new code must then use everything the release left: the proxy password
the release stored (Squid logs the requests as e2euser and the mock sees the
proxy's address), the account token the release stored (the mock records the
token each GraphQL call carried and the one each Login issued), and the agile
checkpoint (the first request asks from it, and no rate is indexed twice).
Every oracle is outside the add-on: the mock's request log, Squid's log, the
checkpoint collection over REST and the index.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and
GITHUB_TOKEN (the latest release's tarball is downloaded); NEW_BUILD (this
build's app directory: in CI an untouched unpack of the shipped dist tarball,
default output/TA-octopusenergy after a local ucc-gen build).
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import release_skip

from conftest import CONTAINER

APP = "TA-octopusenergy"
NS = f"/servicesNS/nobody/{APP}"
SETTINGS = f"{NS}/ta_octopusenergy_settings/proxy"
SETTINGS_CONF = f"{NS}/configs/conf-ta_octopusenergy_settings/proxy"
ACCOUNT_HANDLER = f"{NS}/ta_octopusenergy_account"
KV = f"{NS}/storage/collections/data/TA_octopusenergy_checkpointer"
APP_DIR = f"/opt/splunk/etc/apps/{APP}"
PROXY_CONTAINER = os.environ.get("PROXY_CONTAINER", "ta_octopusenergy_proxy")
MOCK = os.environ.get("MOCK_URL", "http://127.0.0.1:8080").rstrip("/")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", os.path.join(ROOT, "output", APP)))
ACCOUNT = "octoupgrade"
INDEX = "main"
RATE = "AGILE-UPGRADE"
AGILE, IO = "up_agile", "up_io"
INPUTS = [("agile_rates", {"name": AGILE, "account": ACCOUNT, "rate_code": RATE, "index": INDEX,
                           "interval": "3600"}),
          ("intelligent_octopus", {"name": IO, "account": ACCOUNT, "index": INDEX, "interval": "3600"})]


def _docker(*args, user="root", timeout=600):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ta-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError:
        # A job token without contents scope; a public repo's releases need none.
        headers.pop("Authorization", None)
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])
    # The asset API answers with a redirect to a signed download URL, which
    # must be fetched without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=600):
    """Three management API answers in a row, then the KV store ready."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"
    while time.time() < deadline:
        st, body = splunk.request("GET", "/services/kvstore/status", params={"output_mode": "json"})
        if st == 200 and json.loads(body)["entry"][0]["content"]["current"]["status"] == "ready":
            return
        time.sleep(5)
    raise AssertionError("KV store not ready after the restart")


def install(splunk, app_dir):
    """Replace the add-on with app_dir as an upgrade does (local/ and
    metadata/local.meta kept), restart Splunk and wait for it."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def mock_requests():
    with urllib.request.urlopen(MOCK + "/_mock/requests", timeout=30) as r:
        return json.load(r)


def proxy_log():
    out = subprocess.run(["docker", "logs", PROXY_CONTAINER], capture_output=True, text=True, timeout=60)
    rows = []
    for line in (out.stdout + "\n" + out.stderr).splitlines():
        if line.startswith("PROXYLOG "):
            rows.append(dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv))
    return rows


def _ip(container):
    out = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                          container], capture_output=True, text=True, timeout=30)
    return out.stdout.split()[0]


def _checkpoints(splunk):
    st, body = splunk.request("GET", KV, params={"output_mode": "json"})
    assert st in (200, 404), f"read checkpoints -> {st}: {body[:300]}"
    return {d["_key"]: json.loads(d["state"]) for d in json.loads(body)} if st == 200 else {}


def _events(splunk, source, sourcetype):
    return splunk.search(f'search index={INDEX} source="{source}" sourcetype="{sourcetype}" | table _raw',
                         earliest="-30d", latest="+30d", count=5000)


def _wait(cond, timeout, step=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


def _run_once(splunk, create=False):
    """Create (enabled, as default/inputs.conf leaves them) or enable both
    inputs (interval 3600: each runs once, now), wait for their requests to
    settle, disable them. The mock requests made meanwhile."""
    started = time.time()
    for kind, data in INPUTS:
        if create:
            st, body = splunk.request("POST", f"{NS}/data/inputs/{kind}", data=data)
            assert st in (200, 201), f"create {kind}/{data['name']} -> {st}: {body[:300]}"
        else:
            st, body = splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/enable")
            assert st == 200, f"enable {kind}/{data['name']} -> {st}: {body[:300]}"

    def settled():
        reqs = [r for r in mock_requests() if r["at"] >= started]
        return (any(RATE in (r.get("path") or "") for r in reqs)
                and any((r.get("op") or "").endswith("Dispatches") for r in reqs))

    _wait(settled, 240)
    time.sleep(30)  # the rest of both runs: later pages, completed dispatches, checkpoints
    for kind, data in INPUTS:
        splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
    return [r for r in mock_requests() if r["at"] >= started]


def _log(splunk):
    hits = splunk.search('search index=_internal earliest=-30m (source=*agile_rates* OR source=*intelligent_octopus*) '
                         'NOT component=ExecProcessor | head 40 | table _raw source', earliest="-30m", count=40)
    return "\n".join("  {} {}".format(h.get("source", ""), h.get("_raw", "")[:300]) for h in hits)


@pytest.fixture(scope="module")
def upgrade(splunk):
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    release_dir = _extract(_release_tarball(work), work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD)}
    try:
        # 1-2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        st, body = splunk.request("POST", ACCOUNT_HANDLER, data={"name": ACCOUNT,
                                                                 "account_password": "mock-password-ignored"})
        assert st in (200, 201), f"create the account with the release -> {st}: {body[:400]}"
        st, body = splunk.request("POST", SETTINGS, params={"output_mode": "json"}, data={
            "proxy_enabled": "0", "proxy_type": "http", "proxy_url": "proxy", "proxy_port": "3129",
            "proxy_username": "e2euser", "proxy_password": "e2e-p@ss:word", "proxy_rdns": "0"})
        assert st == 200, f"save the Proxy tab with the release -> {st}: {body[:400]}"
        out["release_requests"] = _run_once(splunk, create=True)
        out["release_rates"] = _events(splunk, f"agile_rates://{AGILE}", "octopusenergy:agile_rates")
        out["release_checkpoints"] = _checkpoints(splunk)
        out["release_log"] = _log(splunk)

        # 3: this build over it.
        out["installed_new"] = install(splunk, NEW_BUILD)
        st, body = splunk.request("POST", SETTINGS_CONF, data={"proxy_enabled": "1"})
        assert st == 200, f"tick Enable -> {st}: {body[:300]}"
        log_from = len(proxy_log())
        out["new_requests"] = _run_once(splunk)
        out["proxy_log"] = [r for r in proxy_log()[log_from:] if "mock:8080" in r.get("url", "")]
        out["new_rates"] = _events(splunk, f"agile_rates://{AGILE}", "octopusenergy:agile_rates")
        out["new_io"] = _events(splunk, f"intelligent_octopus://{IO}", "octopusenergy:io:planneddispatch")
        out["new_checkpoints"] = _checkpoints(splunk)
        out["new_log"] = _log(splunk)
        out["inputs"] = {kind: splunk.get_json(f"{NS}/data/inputs/{kind}/{data['name']}")["entry"][0]["content"]
                         for kind, data in INPUTS}
        out["ips"] = {"splunk": _ip(CONTAINER), "proxy": _ip(PROXY_CONTAINER)}
        yield out
    finally:
        for kind, data in INPUTS:
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
            splunk.request("DELETE", f"{NS}/data/inputs/{kind}/{data['name']}")
        splunk.request("POST", SETTINGS, params={"output_mode": "json"}, data={
            "proxy_enabled": "0", "proxy_type": "http", "proxy_url": "", "proxy_port": "",
            "proxy_username": "", "proxy_password": "", "proxy_rdns": "0"})
        splunk.request("DELETE", f"{ACCOUNT_HANDLER}/{ACCOUNT}")
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _short(reqs):
    return [(r.get("client"), r.get("op") or (r.get("path") or "")[:70]) for r in reqs][:8]


def _diag(u):
    return (f"\nrelease {u['release_version']} -> build {u['new_version']}"
            f"\nrelease requests: {_short(u.get('release_requests', []))}"
            f"\nnew requests: {_short(u.get('new_requests', []))}"
            f"\nproxy log: {[(r.get('port'), r.get('status'), r.get('method'), r.get('user')) for r in u.get('proxy_log', [])][:6]}"
            f"\ncheckpoints: release {u.get('release_checkpoints')} new {u.get('new_checkpoints')}"
            f"\nrelease log:\n{u.get('release_log', '')}\nnew log:\n{u.get('new_log', '')}")


def _key():
    return f"agile_rates__{AGILE}_start_time"


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_collected_logged_in_and_checkpointed(upgrade):
    # Precondition for everything below.
    reqs = upgrade["release_requests"]
    assert upgrade["release_rates"], "the release indexed no rates" + _diag(upgrade)
    assert [r for r in reqs if r.get("op") == "Login" and r.get("issued")], "the release never logged in" + _diag(upgrade)
    assert _key() in upgrade["release_checkpoints"], _diag(upgrade)


def test_new_code_uses_the_proxy_password_the_release_stored(upgrade):
    reqs = upgrade["new_requests"]
    assert reqs, "the upgraded inputs sent nothing" + _diag(upgrade)
    assert {r.get("client") for r in reqs} == {upgrade["ips"]["proxy"]}, (
        f"expected every request from the proxy {upgrade['ips']['proxy']}" + _diag(upgrade))
    authed = [r for r in upgrade["proxy_log"] if r.get("port") == "3129" and r.get("user") == "e2euser"]
    assert authed and all(r.get("status", "").endswith("/200") for r in authed), _diag(upgrade)


def test_new_code_uses_the_account_token_the_release_stored(upgrade):
    issued = {r["issued"] for r in upgrade["release_requests"] if r.get("op") == "Login" and r.get("issued")}
    dispatches = [r for r in upgrade["new_requests"] if (r.get("op") or "").endswith("Dispatches")]
    assert dispatches and {r.get("auth") for r in dispatches} <= issued, (
        "the upgraded collector did not use the token the release stored" + _diag(upgrade))
    assert not [r for r in upgrade["new_requests"] if r.get("op") == "Login"], (
        "logged in again instead of using the stored token" + _diag(upgrade))
    assert upgrade["new_io"], "no dispatches indexed after the upgrade" + _diag(upgrade)


def test_new_code_resumes_from_the_release_checkpoint(upgrade):
    checkpoint = upgrade["release_checkpoints"][_key()]
    # The checkpoint is "YYYY-MM-DD HH:MM:SS" in older releases and "YYYY-MM-DDTHH:MM:SSZ" in newer ones;
    # the request asks from it in the second form either way.
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            want = datetime.datetime.strptime(checkpoint, fmt).strftime("%Y-%m-%dT%H:%M:%SZ")
            break
        except ValueError:
            continue
    else:
        raise AssertionError(f"unrecognised checkpoint format: {checkpoint!r}")
    first = [r for r in upgrade["new_requests"] if RATE in (r.get("path") or "")]
    assert first, _diag(upgrade)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(first[0]["path"]).query)
    assert query.get("period_from") == [want], f"asked {query.get('period_from')}, checkpoint {checkpoint}" + _diag(upgrade)


def test_no_rate_is_indexed_twice(upgrade):
    slots = [json.loads(e["_raw"]).get("valid_from") for e in upgrade["new_rates"]]
    dupes = sorted({s for s in slots if slots.count(s) > 1})
    assert not dupes and len(slots) >= len(upgrade["release_rates"]), f"dupes {dupes[:5]}" + _diag(upgrade)


def test_inputs_kept_their_names_and_fields(upgrade):
    assert upgrade["inputs"]["agile_rates"].get("rate_code") == RATE, upgrade["inputs"]
    assert upgrade["inputs"]["intelligent_octopus"].get("account") == ACCOUNT, upgrade["inputs"]


def test_new_code_logs_to_the_same_files(upgrade):
    assert "TA-octopusenergy_agile_rates.log" in upgrade["new_log"], _diag(upgrade)
    assert "TA-octopusenergy_intelligent_octopus.log" in upgrade["new_log"], _diag(upgrade)
