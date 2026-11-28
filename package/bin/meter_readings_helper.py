"""meter_readings input (globalConfig.json inputHelperModule; ucc-gen
generates bin/meter_readings.py, which calls validate_input and stream_events
here)."""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import datetime
import json

from splunklib import modularinput as smi

from octopus_modinput import OCTOPUS_API_BASE, run_inputs
from octopus_paging import iter_pages, parse_api_time

INPUT_TYPE = "meter_readings"


def validate_input(definition: smi.ValidationDefinition):
    return


def stream_events(inputs: smi.InputDefinition, ew: smi.EventWriter):
    run_inputs(INPUT_TYPE, inputs, ew, collect_input)


def round_minutes(dt, direction, resolution):
    new_minute = (dt.minute // resolution + (1 if direction == 'up' else 0)) * resolution
    return dt + datetime.timedelta(minutes=new_minute - dt.minute)


def collect_input(octopus, input_name, input_item, ew):
    octopus.set_meter(input_item['meter'])
    mpan = octopus.meter_mpan
    serial = octopus.meter_serial
    meter_type = octopus.meter_type
    checkpoint_key = octopus.input_checkpoint_key(input_name)
    start_time = octopus.get_input_check_point(input_name)

    if not start_time:
        start_time = "2020-01-01T00:00:00Z" #input_item['start_date']
    octopus.log_warning(f"start_time={start_time}")
    if '.' not in start_time:
        start_time = start_time + '.0'
    start_dt = datetime.datetime.strptime(start_time,"%Y-%m-%dT%H:%M:%S%z.%f").replace(tzinfo=None)
    now = round_minutes(datetime.datetime.now(),'down',30)
    end_dt = start_dt + datetime.timedelta(days=365)
    if end_dt < start_dt:
        octopus.log_warning("Not running as start time is later than end time")
        exit(0)

    octopus.log_info(f"Getting data for {start_dt} to {end_dt}")

    if end_dt-start_dt == 0:
        octopus.log_warning("Nothing to do!")
        exit(0)
    if meter_type=="Gas":
        meter_type_url_segment = "gas-meter-points"
    elif meter_type=="Electric":
        meter_type_url_segment = "electricity-meter-points"
    else:
        octopus.log_critical(f"Unknown meter_type={meter_type}")
        meter_type_url_segment = ""
        exit(1)

    url=f"{OCTOPUS_API_BASE}/v1/{meter_type_url_segment}/{mpan}/meters/{serial}/consumption/?period_from={start_dt.isoformat()}&period_to={end_dt.isoformat()}&page_size=25000"
    octopus.log_warning(f"Getting url={url}")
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
    newest_end_raw = None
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
            newest_end, newest_end_raw = end, reading['interval_end']
    octopus.log_info(f"Wrote {len(seen)} readings from {pages} page(s)")
    if newest_end_raw is not None:
        octopus.save_check_point(checkpoint_key, str(newest_end_raw))
    elif end_dt < now:
        # An empty window wholly in the past (before the meter was fitted,
        # or a gap) must not pin the checkpoint, or every run re-asks for
        # the same empty year and the input never reaches real data.
        octopus.log_info(f"No readings between {start_dt} and {end_dt}; moving the checkpoint on")
        octopus.save_check_point(checkpoint_key, end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
