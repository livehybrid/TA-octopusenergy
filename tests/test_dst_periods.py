"""Periods sent to Octopus are aware UTC, whatever form the checkpoint is in.

No Splunk needed: the collectors' collect_input runs against stand-ins for
splunklib and octopus_modinput, and a fake account that records every URL it
is asked to fetch. Expected instants come from zoneinfo (the tz database),
which the add-on does not use, and the URLs are read back with urllib.

The defect: meter_readings dropped the checkpoint's offset and sent the time
naive. Octopus reads a naive time as Europe/London, and 2026-10-25T01:00 is
the hour the clocks go back, so every request from the checkpoint
2026-10-25T01:00:00Z was refused with 400 and the input stuck there. It also
asked for a year ahead.
"""
import datetime
import importlib
import pathlib
import re
import sys
import types
import urllib.parse
import zoneinfo

import pytest

BIN = pathlib.Path(__file__).resolve().parents[1] / "package" / "bin"
UTC = datetime.timezone.utc
LONDON = zoneinfo.ZoneInfo("Europe/London")
AWARE_UTC = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
NOW = datetime.datetime(2026, 12, 17, 10, 47, 12, tzinfo=UTC)


class FakeOctopus:
    """Just enough of OctopusInput: records URLs and saved checkpoints."""

    def __init__(self, stored, pages=None):
        self.stored = stored
        self.pages = pages or {}
        self.urls = []
        self.saved = {}
        self.account_config = {"access_token": "t"}

    def set_meter(self, meter):
        self.meter_type, self.meter_mpan, self.meter_serial, self.meter_mac = meter.split("#")

    def input_checkpoint_key(self, name, suffix="start_time"):
        return name + "_key"

    def get_input_check_point(self, name, suffix="start_time"):
        return self.stored

    def get_check_point(self, key):
        return self.stored

    def save_check_point(self, key, state):
        self.saved[key] = state

    def delete_check_point(self, key):
        pass

    def load_account(self, *a, **k):
        pass

    def send(self, url, method, **kwargs):
        self.urls.append(url)
        body = self.pages.get(len(self.urls), {"results": [], "next": None})
        return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    def log_info(self, msg):
        pass

    log_debug = log_warning = log_error = log_critical = log_info


class Writer:
    def __init__(self):
        self.events = []

    def write_event(self, event):
        self.events.append(event)


@pytest.fixture
def helpers(monkeypatch):
    """Import the collectors with splunklib and octopus_modinput stubbed."""
    smi = types.ModuleType("splunklib.modularinput")
    smi.Event = lambda **kw: kw
    smi.InputDefinition = smi.ValidationDefinition = smi.EventWriter = object
    splunklib = types.ModuleType("splunklib")
    splunklib.modularinput = smi
    modinput = types.ModuleType("octopus_modinput")
    modinput.OCTOPUS_API_BASE = "https://api.example"
    modinput.run_inputs = None
    for name, mod in {"import_declare_test": types.ModuleType("import_declare_test"), "splunklib": splunklib,
                      "splunklib.modularinput": smi, "octopus_modinput": modinput}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.syspath_prepend(str(BIN))
    loaded = {}
    for name in ("octopus_paging", "meter_readings_helper", "agile_rates_helper"):
        monkeypatch.delitem(sys.modules, name, raising=False)
        loaded[name] = importlib.import_module(name)
    yield types.SimpleNamespace(**loaded)
    for name in ("meter_readings_helper", "agile_rates_helper"):
        sys.modules.pop(name, None)


def _periods(url):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return q["period_from"][0], q["period_to"][0]


def _instant(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _london(*args, fold=0):
    return datetime.datetime(*args, tzinfo=LONDON, fold=fold).astimezone(UTC)


METER = "Electric#1200012345678#SERIAL01#"

# (stored checkpoint, the instant it means)
CHECKPOINTS = [
    # What production holds: the API's interval_end after the 00:30Z reading.
    ("2026-10-25T01:00:00Z", _london(2026, 10, 25, 1, 0, fold=1)),
    ("2026-10-25T01:00:00+00:00", _london(2026, 10, 25, 1, 0, fold=1)),
    # The first 01:00, as the API writes it in BST.
    ("2026-10-25T01:00:00+01:00", _london(2026, 10, 25, 1, 0, fold=0)),
    # Naive: London, fold=0 (the earlier instant).
    ("2026-10-25T01:00:00", _london(2026, 10, 25, 1, 0, fold=0)),
    ("2026-10-25T01:30:00", _london(2026, 10, 25, 1, 30, fold=0)),
    ("2026-03-29T01:30:00", _london(2026, 3, 29, 1, 30, fold=0)),  # does not exist in London
    ("2026-07-01 12:00:00", _london(2026, 7, 1, 12, 0)),
]


@pytest.mark.parametrize("stored,instant", CHECKPOINTS, ids=[c[0] for c in CHECKPOINTS])
def test_meter_periods_are_aware_utc_and_capped(helpers, stored, instant):
    octo = FakeOctopus(stored)
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer(), now=NOW)
    assert len(octo.urls) == 1, octo.urls
    period_from, period_to = _periods(octo.urls[0])
    assert AWARE_UTC.match(period_from) and AWARE_UTC.match(period_to), octo.urls[0]
    assert _instant(period_from) == instant, f"{stored} -> {period_from}, expected {instant}"
    # Capped at the current half hour, not a year ahead.
    assert _instant(period_to) == datetime.datetime(2026, 12, 17, 10, 30, tzinfo=UTC), octo.urls[0]


def test_meter_period_to_is_never_after_the_real_now(helpers):
    octo = FakeOctopus("2026-10-25T01:00:00Z")
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer())
    period_from, period_to = _periods(octo.urls[0])
    assert AWARE_UTC.match(period_to) and _instant(period_to) <= datetime.datetime.now(UTC), octo.urls[0]


def test_meter_old_window_still_spans_a_year(helpers):
    octo = FakeOctopus("2024-01-01T00:00:00Z")
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer(), now=NOW)
    assert _periods(octo.urls[0]) == ("2024-01-01T00:00:00Z", "2024-12-31T00:00:00Z")
    # An empty window wholly in the past moves the checkpoint to its end.
    assert list(octo.saved.values()) == ["2024-12-31T00:00:00Z"]


def test_meter_capped_empty_window_keeps_the_checkpoint(helpers):
    octo = FakeOctopus("2026-12-17T08:00:00Z")
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer(), now=NOW)
    assert len(octo.urls) == 1 and not octo.saved, (octo.urls, octo.saved)


def test_meter_checkpoint_at_now_sends_nothing(helpers):
    octo = FakeOctopus("2026-12-17T10:30:00Z")
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer(), now=NOW)
    assert not octo.urls and not octo.saved


def test_meter_checkpoint_is_saved_as_aware_utc(helpers):
    # The API writes BST interval_ends with +01:00; the checkpoint is saved in UTC.
    page = {"results": [{"interval_start": "2026-07-01T12:00:00+01:00", "interval_end": "2026-07-01T12:30:00+01:00",
                         "consumption": 0.1}], "next": None}
    octo = FakeOctopus("2026-07-01T10:00:00Z", pages={1: page})
    helpers.meter_readings_helper.collect_input(octo, "meter_readings://m", {"meter": METER, "account": "a",
                                                                            "index": "i"}, Writer(), now=NOW)
    assert list(octo.saved.values()) == ["2026-07-01T11:30:00Z"]


@pytest.mark.parametrize("stored", ["2026-10-25 01:00:00", "2026-10-25T01:00:00Z"])
def test_agile_reads_both_checkpoint_forms_and_saves_aware_utc(helpers, stored):
    # agile_rates always wrote UTC (naive up to 1.2.0), so naive is UTC here.
    page = {"results": [{"valid_from": "2026-10-25T01:00:00Z", "valid_to": "2026-10-25T01:30:00Z"}], "next": None}
    octo = FakeOctopus(stored, pages={1: page})
    helpers.agile_rates_helper.collect_input(octo, "agile_rates://r", {"rate_code": "R", "index": "i"}, Writer())
    period_from, period_to = _periods(octo.urls[0])
    assert period_from == "2026-10-25T01:00:00Z" and AWARE_UTC.match(period_to), octo.urls[0]
    assert list(octo.saved.values()) == ["2026-10-25T01:30:00Z"]


def test_london_rule_matches_the_tz_database(helpers):
    """Every half hour of 2025 to 2027, naive London -> UTC as zoneinfo fold=0 has it."""
    to_utc = helpers.octopus_paging.london_to_utc
    t = datetime.datetime(2025, 1, 1)
    wrong = []
    while t < datetime.datetime(2028, 1, 1):
        want = t.replace(tzinfo=LONDON, fold=0).astimezone(UTC)
        if to_utc(t) != want:
            wrong.append((t, to_utc(t), want))
        t += datetime.timedelta(minutes=30)
    assert not wrong, wrong[:4]
