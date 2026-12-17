"""
A meter_readings input stuck at the October 2026 clock change recovers by itself.

Production (Dec 2026): the checkpoint sat at 2026-10-25T01:00:00Z, the end of
the last reading written. The collector dropped the offset and asked for
period_from=2026-10-25T01:00:00 with no zone; Octopus reads that as London
time, where 01:00 to 02:00 happened twice that night, and answered 400 on
every run, so the checkpoint never moved.

Here the checkpoint is seeded in the KV store before the input exists, in the
form production holds ('...Z', what the API wrote) and in naive form, and the
inputs then run against the mock, which refuses a naive period in an
ambiguous or non-existent London hour the way the real API does. The mock's
MOCKDST meters have readings from 2026-10-24 to now.

Oracles the collector never consults: the mock's own request log (status and
query of every consumption request), events read back from the index with
`stats count by interval_start`, and expected slots built from
/_mock/dataset and zoneinfo.
"""
from __future__ import annotations

import calendar
import datetime
import json
import os
import re
import time
import urllib.parse
import urllib.request
import zoneinfo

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
ACCOUNT = "octodst"
INDEX = "octo_dst"
MOCK = os.environ.get("OCTOPUS_MOCK_URL", "http://127.0.0.1:8080")
COLLECTION = "TA_octopusenergy_checkpointer"
CKPT = f"{NS}/storage/collections/data/{COLLECTION}"
SLOT = 1800
UTC = datetime.timezone.utc
LONDON = zoneinfo.ZoneInfo("Europe/London")
AWARE_UTC = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
EARLIEST = str(calendar.timegm((2026, 10, 20, 0, 0, 0)))

# name -> (meter serial, seeded checkpoint, the instant the input must resume from)
INPUTS = {
    # Production's checkpoint: the API's interval_end after the 00:30Z reading.
    "dst_z": ("MOCKDST01", "2026-10-25T01:00:00Z",
              datetime.datetime(2026, 10, 25, 1, 0, tzinfo=LONDON, fold=1).astimezone(UTC)),
    # The same wall time with no offset: London, the earlier instant (fold=0).
    "dst_naive": ("MOCKDST02", "2026-10-25T01:00:00",
                  datetime.datetime(2026, 10, 25, 1, 0, tzinfo=LONDON, fold=0).astimezone(UTC)),
}


def _epoch(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _fmt(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _mock(path):
    with urllib.request.urlopen(MOCK + path, timeout=10) as r:
        return json.load(r)


def _consumption_requests(serial):
    return [r for r in _mock("/_mock/requests") if f"/meters/{serial}/consumption" in (r.get("path") or "")]


def _checkpoint(splunk, key):
    rows = splunk.get_json(CKPT, query=json.dumps({"_key": key}))
    return json.loads(rows[0]["state"]) if rows else None


def _slot_counts(splunk, name):
    rows = splunk.search(
        f'search index={INDEX} source="meter_readings://{name}" | spath interval_start | stats count by interval_start',
        earliest=EARLIEST, latest="+1d", count=20000)
    return {r["interval_start"]: int(r["count"]) for r in rows}


def _diag(splunk, serial):
    reqs = [(r.get("status"), _query(r["path"])) for r in _consumption_requests(serial)][:4]
    rows = splunk.search(
        "search index=_internal earliest=-20m (source=*meter_readings* OR (component=ExecProcessor meter_readings)) "
        "| head 20 | table _raw", earliest="-20m", count=20)
    return (f"\nmock requests for {serial}: {reqs}\n"
            + "\n".join("  " + r.get("_raw", "")[:300] for r in rows))


def _query(path):
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).items()}


@pytest.fixture(scope="module")
def recovered(splunk):
    """Seed the stuck checkpoints, create the inputs, wait for them to catch up."""
    st, body = splunk.request("POST", "/services/data/indexes", data={"name": INDEX})
    assert st in (200, 201, 409), f"create index -> {st}: {body[:200]}"
    st, body = splunk.request("POST", f"{NS}/storage/collections/config",
                              data={"name": COLLECTION, "field.state": "string"})
    assert st in (200, 201, 409), f"create checkpoint collection -> {st}: {body[:200]}"
    seeds = [{"_key": f"meter_readings__{name}_start_time", "state": json.dumps(stored)}
             for name, (_, stored, _) in INPUTS.items()]
    st, body = splunk.request_json("POST", f"{CKPT}/batch_save", json.dumps(seeds))
    assert st in (200, 201), f"seed checkpoints -> {st}: {body[:200]}"
    for name, (_, stored, _) in INPUTS.items():
        assert _checkpoint(splunk, f"meter_readings__{name}_start_time") == stored, "seed did not land"

    st, body = splunk.request("POST", f"{NS}/ta_octopusenergy_account",
                              data={"name": ACCOUNT, "account_password": "mock-password-ignored"})
    assert st in (200, 201, 409), f"create account -> {st}: {body[:300]}"
    for name, (serial, _, _) in INPUTS.items():
        data = {"name": name, "account": ACCOUNT, "index": INDEX,
                "meter": f"Electric#1200012345678#{serial}#", "interval": "10"}
        st, body = splunk.request("POST", f"{NS}/data/inputs/meter_readings", data=data)
        assert st in (200, 201, 409), f"create meter_readings {name} -> {st}: {body[:300]}"
        splunk.request("POST", f"{NS}/data/inputs/meter_readings/{name}/enable")

    ds = _mock("/_mock/dataset")["consumption"]
    assert all(s.startswith(ds["dst_serial_prefix"]) for s, _, _ in INPUTS.values())
    first = _epoch(ds["dst_first_interval_start"])
    assert first < _epoch("2026-10-25T00:00:00Z"), "mock DST meters must have readings before the change"

    out = {}
    deadline = time.time() + 420
    pending = set(INPUTS)
    while pending and time.time() < deadline:
        last = _epoch(_mock("/_mock/dataset")["consumption"]["last_interval_end"])
        for name in sorted(pending):
            ckpt = _checkpoint(splunk, f"meter_readings__{name}_start_time")
            if ckpt and ckpt != INPUTS[name][1] and _epoch(ckpt) == last:
                expected = {_fmt(t) for t in range(int(INPUTS[name][2].timestamp()), int(last), SLOT)}
                counts = _slot_counts(splunk, name)
                if sum(counts.values()) >= len(expected):
                    out[name] = {"ckpt": ckpt, "counts": counts, "expected": expected, "last": last}
                    pending.discard(name)
        if pending:
            time.sleep(10)
    for name in pending:
        last = _epoch(_mock("/_mock/dataset")["consumption"]["last_interval_end"])
        out[name] = {"ckpt": _checkpoint(splunk, f"meter_readings__{name}_start_time"),
                     "counts": _slot_counts(splunk, name),
                     "expected": {_fmt(t) for t in range(int(INPUTS[name][2].timestamp()), int(last), SLOT)},
                     "last": last}
    yield out
    for name in INPUTS:
        splunk.request("POST", f"{NS}/data/inputs/meter_readings/{name}/disable")
        splunk.request("DELETE", f"{NS}/data/inputs/meter_readings/{name}")
    splunk.request("DELETE", f"{NS}/ta_octopusenergy_account/{ACCOUNT}")


@pytest.mark.parametrize("name", list(INPUTS))
def test_every_request_is_accepted_and_sends_utc(splunk, recovered, name):
    serial = INPUTS[name][0]
    reqs = _consumption_requests(serial)
    assert reqs, f"{name} never asked the mock for consumption" + _diag(splunk, serial)
    refused = [(r.get("status"), _query(r["path"])) for r in reqs if r.get("status") != 200]
    assert not refused, f"{len(refused)} of {len(reqs)} requests refused, e.g. {refused[:2]}" + _diag(splunk, serial)
    naive = [_query(r["path"]) for r in reqs
             if not (AWARE_UTC.match(_query(r["path"]).get("period_from", ""))
                     and AWARE_UTC.match(_query(r["path"]).get("period_to", "")))]
    assert not naive, f"periods not sent as aware UTC: {naive[:2]}"


@pytest.mark.parametrize("name", list(INPUTS))
def test_first_request_resumes_at_the_checkpoint_and_stops_at_now(splunk, recovered, name):
    serial, stored, instant = INPUTS[name]
    reqs = _consumption_requests(serial)
    assert reqs, f"{name} sent nothing" + _diag(splunk, serial)
    q = _query(reqs[0]["path"])
    assert _epoch(q["period_from"]) == instant.timestamp(), f"checkpoint {stored} -> asked from {q['period_from']}"
    asked_at = reqs[0]["at"]
    assert _epoch(q["period_to"]) <= asked_at, f"period_to {q['period_to']} is after the request time {_fmt(asked_at)}"


@pytest.mark.parametrize("name", list(INPUTS))
def test_readings_after_the_repeated_hour_are_indexed_once(splunk, recovered, name):
    serial = INPUTS[name][0]
    got = recovered[name]
    counts, expected = got["counts"], got["expected"]
    assert "2026-10-25T01:00:00Z" in counts and "2026-10-25T02:00:00Z" in counts, (
        f"nothing indexed past the repeated hour: {len(counts)} slots" + _diag(splunk, serial))
    # A slot published after the wait read the dataset may already be in.
    missing = sorted(expected - set(counts))
    extra = sorted(k for k in set(counts) - expected if _epoch(k) < got["last"])
    dups = sorted(k for k, v in counts.items() if v > 1)
    assert not missing and not extra and not dups, (
        f"{len(counts)} slots indexed, {len(expected)} expected; missing {missing[:3]} extra {extra[:3]} "
        f"duplicated {dups[:3]}")


@pytest.mark.parametrize("name", list(INPUTS))
def test_checkpoint_advances_to_the_newest_reading_in_utc(splunk, recovered, name):
    ckpt = recovered[name]["ckpt"]
    newest = _mock("/_mock/dataset")["consumption"]["last_interval_end"]
    assert ckpt != INPUTS[name][1], f"checkpoint never moved from {ckpt}" + _diag(splunk, INPUTS[name][0])
    assert AWARE_UTC.match(str(ckpt)), f"checkpoint {ckpt!r} is not stored as aware UTC"
    # The newest slot can move on by one between the wait and this read.
    assert _epoch(newest) - SLOT <= _epoch(ckpt) <= _epoch(newest), f"checkpoint {ckpt}, newest reading ends {newest}"
