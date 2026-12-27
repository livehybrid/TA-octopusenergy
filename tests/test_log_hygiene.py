"""
The meter identifiers (MPAN and meter serial) stay out of the logs.

The consumption URL is /v1/electricity-meter-points/<mpan>/meters/<serial>/...
and the MPAN and serial identify a home. Before this guard the collector wrote
that URL at WARNING on every run, and a failed request quoted it again in the
logged exception.

Two inputs run against the mock with distinctive values: one succeeds, one is
refused with 503 (the mock answers 503 for a serial starting MOCKFAIL). The
log lines are then read back from _internal.

Oracles the collector never consults: the raw values are searched for as plain
text in the indexed log lines, and the positive control looks for the masked
form (last 4 characters kept) in the same lines, so an empty result cannot
pass for "nothing leaked".
"""
from __future__ import annotations

import os
import time
import urllib.parse

import pytest

_mgmt_host = urllib.parse.urlparse(
    os.environ.get("SPLUNK_MGMT_URL", "https://127.0.0.1:8089")
).hostname or "127.0.0.1"
pytestmark = pytest.mark.skipif(
    _mgmt_host not in ("127.0.0.1", "localhost", "::1"),
    reason="mock upstream runs on the test runner; a remote Splunk cannot reach it",
)

APP = "TA-octopusenergy"
NS = f"/servicesNS/nobody/{APP}"
ACCOUNT = "octohyg"
INDEX = "octo_hyg"
MPAN = "1987654321098"
OK_SERIAL = "MOCKOKHYG55501"
FAIL_SERIAL = "MOCKFAILHYG66602"
INPUTS = {"hyg_ok": OK_SERIAL, "hyg_fail": FAIL_SERIAL}


def _masked(value):
    return "*" * (len(value) - 4) + value[-4:]


def _lines(splunk, where):
    """_raw of the add-on's meter_readings log lines (file source, in _internal)."""
    rows = splunk.search(
        'search index=_internal earliest=-30m source=*TA-octopusenergy*meter_readings* '
        f'| where {where} | table _raw',
        earliest="-30m", count=500)
    return [r.get("_raw", "") for r in rows]


def _like(text):
    return f'like(_raw,"%{text}%")'


@pytest.fixture(scope="module")
def ran(splunk):
    st, body = splunk.request("POST", "/services/data/indexes", data={"name": INDEX})
    assert st in (200, 201, 409), f"create index -> {st}: {body[:200]}"
    st, body = splunk.request("POST", f"{NS}/ta_octopusenergy_account",
                              data={"name": ACCOUNT, "account_password": "mock-password-ignored"})
    assert st in (200, 201, 409), f"create account -> {st}: {body[:300]}"
    for name, serial in INPUTS.items():
        data = {"name": name, "account": ACCOUNT, "index": INDEX,
                "meter": f"Electric#{MPAN}#{serial}#", "interval": "10"}
        st, body = splunk.request("POST", f"{NS}/data/inputs/meter_readings", data=data)
        assert st in (200, 201, 409), f"create meter_readings {name} -> {st}: {body[:300]}"
        splunk.request("POST", f"{NS}/data/inputs/meter_readings/{name}/enable")
    # Both inputs have logged their request line and the failed one its exception.
    deadline = time.time() + 300
    seen = {}
    while time.time() < deadline:
        seen = {
            "ok": _lines(splunk, _like("Getting url=") + " AND " + _like(_masked(OK_SERIAL))),
            "fail": _lines(splunk, _like("Getting url=") + " AND " + _like(_masked(FAIL_SERIAL))),
            "error": _lines(splunk, _like("run failed")),
        }
        if all(seen.values()):
            break
        time.sleep(10)
    yield seen
    for name in INPUTS:
        splunk.request("POST", f"{NS}/data/inputs/meter_readings/{name}/disable")
        splunk.request("DELETE", f"{NS}/data/inputs/meter_readings/{name}")
    splunk.request("DELETE", f"{NS}/ta_octopusenergy_account/{ACCOUNT}")


def test_positive_control_masked_request_lines_are_logged(ran):
    """Without this a silent log would pass the leak checks below."""
    assert ran["ok"], "no 'Getting url=' line with the masked serial of the successful input"
    assert ran["fail"], "no 'Getting url=' line with the masked serial of the failing input"
    assert any(_masked(MPAN) in line for line in ran["ok"] + ran["fail"]), "masked MPAN not in the request line"


def test_positive_control_failed_request_is_logged(ran):
    assert ran["error"], "the refused request never reached a 'run failed' line"
    assert any("503" in line for line in ran["error"]), "the logged failure is not the mock's 503"


@pytest.mark.parametrize("value", [MPAN, OK_SERIAL, FAIL_SERIAL])
def test_raw_identifier_is_in_no_add_on_log_line(splunk, ran, value):
    leaked = _lines(splunk, _like(value))
    # Never echo the value itself: say how many lines and which line type.
    assert not leaked, f"{len(leaked)} add-on log lines carry an unmasked identifier ({len(value)} chars)"


def test_failed_request_line_is_masked_too(ran):
    assert not any(MPAN in line or FAIL_SERIAL in line for line in ran["error"])
    assert any(_masked(FAIL_SERIAL) in line for line in ran["error"]), (
        "the logged failure does not show the masked serial, so it may not be quoting the URL at all")


def test_request_line_is_not_a_warning(ran):
    lines = ran["ok"] + ran["fail"]
    assert lines, "no request lines to judge"
    assert not any("WARNING" in line for line in lines)
