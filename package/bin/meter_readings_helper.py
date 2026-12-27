"""meter_readings input (globalConfig.json inputHelperModule; ucc-gen
generates bin/meter_readings.py, which calls validate_input and stream_events
here)."""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import datetime
import json

from splunklib import modularinput as smi

from octopus_modinput import OCTOPUS_API_BASE, run_inputs
from octopus_paging import floor_half_hour, iter_pages, parse_api_time, parse_checkpoint, utc_iso

INPUT_TYPE = "meter_readings"
# How far one run reaches. Every page is followed, and the window never
# passes the current half hour.
WINDOW_DAYS = 365
FIRST_START = "2020-01-01T00:00:00Z"


def validate_input(definition: smi.ValidationDefinition):
    return


def stream_events(inputs: smi.InputDefinition, ew: smi.EventWriter):
    run_inputs(INPUT_TYPE, inputs, ew, collect_input)


def load_start(stored):
    """Where the input resumes, as aware UTC.

    Every checkpoint this input has saved carries an offset: the API's own
    interval_end ('...Z' or '...+01:00') up to 1.2.0, aware UTC ('...Z')
    since. A naive value was never written (the old strict '%z' parse
    would have failed on one), so one can only be a hand edit. It is read
    as Europe/London with fold=0, the way the API reads a naive time and
    the way the old code's requests were read: the earlier instant, so an
    ambiguous hour is fetched again rather than skipped.
    """
    return parse_checkpoint(stored or FIRST_START, naive="london")


def collect_input(octopus, input_name, input_item, ew, now=None):
    octopus.set_meter(input_item['meter'])
    mpan = octopus.meter_mpan
    serial = octopus.meter_serial
    meter_type = octopus.meter_type
    checkpoint_key = octopus.input_checkpoint_key(input_name)
    stored = octopus.get_input_check_point(input_name)
    octopus.log_info(f"start_time={stored}")
    # Aware UTC throughout, sent with 'Z'. The start used to lose its offset
    # and go out naive, which the API reads as London time: from the
    # checkpoint 2026-10-25T01:00:00Z that is the hour the clocks went back,
    # and every request was refused with 400 from then on.
    start_dt = load_start(stored)
    limit = floor_half_hour(now or datetime.datetime.now(datetime.timezone.utc))
    full_end = start_dt + datetime.timedelta(days=WINDOW_DAYS)
    # Never ask past the current half hour (this asked for a year ahead).
    end_dt = min(full_end, limit)
    if end_dt <= start_dt:
        octopus.log_info(f"Nothing to do: the checkpoint {utc_iso(start_dt)} is at the current half hour")
        return

    octopus.log_info(f"Getting data for {utc_iso(start_dt)} to {utc_iso(end_dt)}")

    if meter_type=="Gas":
        meter_type_url_segment = "gas-meter-points"
    elif meter_type=="Electric":
        meter_type_url_segment = "electricity-meter-points"
    else:
        raise ValueError(f"Unknown meter_type={meter_type}")

    url = (f"{OCTOPUS_API_BASE}/v1/{meter_type_url_segment}/{mpan}/meters/{serial}/consumption/"
           f"?period_from={utc_iso(start_dt)}&period_to={utc_iso(end_dt)}&page_size=25000")
    octopus.log_info(f"Getting url={url}")  # the log handler masks the MPAN and serial (octopus_modinput.MeterIdFilter)
    octopus.load_account(input_item['account'])
    headers = { "Authorization" : octopus.account_config['access_token']}

    def fetch(page_url):
        response = octopus.send(page_url, "GET", headers=headers, verify=True, timeout=30)
        response.raise_for_status()
        return response.json()

    # Follow every page. The API caps page_size (25000 here) and the
    # results are newest first, so stopping after page one would keep
    # the newest readings, checkpoint past them and lose the rest.
    seen = set()
    newest_end = None
    pages = 0
    for page, reading in iter_pages(fetch, url, api_base=OCTOPUS_API_BASE):
        pages = page
        slot = reading.get('interval_start')
        if slot in seen:
            continue
        seen.add(slot)
        event = smi.Event(time=slot, host="localhost", index=input_item['index'], source=input_name,
                          sourcetype=f"octopusenergy:meter_reading:{meter_type}", data=json.dumps(reading),
                          done=True, unbroken=True)
        ew.write_event(event)
        end = parse_api_time(reading['interval_end'])
        if newest_end is None or end > newest_end:
            newest_end = end
    octopus.log_info(f"Wrote {len(seen)} readings from {pages} page(s)")
    if newest_end is not None:
        octopus.save_check_point(checkpoint_key, utc_iso(newest_end))
    elif full_end <= limit:
        # An empty window wholly in the past (before the meter was fitted,
        # or a gap) must not pin the checkpoint, or every run re-asks for
        # the same empty year and the input never reaches real data. A
        # window cut at the current half hour stays put: readings arrive
        # late.
        octopus.log_info(f"No readings between {utc_iso(start_dt)} and {utc_iso(end_dt)}; moving the checkpoint on")
        octopus.save_check_point(checkpoint_key, utc_iso(end_dt))
