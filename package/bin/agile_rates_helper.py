"""agile_rates input (globalConfig.json inputHelperModule; ucc-gen generates
bin/agile_rates.py, which calls validate_input and stream_events here)."""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import datetime
import json

from splunklib import modularinput as smi

from octopus_modinput import OCTOPUS_API_BASE, run_inputs
from octopus_paging import iter_pages, parse_api_time, parse_checkpoint, utc_iso

INPUT_TYPE = "agile_rates"
# Days requested per run. Every page is followed, so this only bounds how far
# one run reaches; future slots that are not published yet come back empty.
WINDOW_DAYS = 7
LEGACY_CHECKPOINT_KEY = "start_time"


def validate_input(definition: smi.ValidationDefinition):
    return


def stream_events(inputs: smi.InputDefinition, ew: smi.EventWriter):
    run_inputs(INPUT_TYPE, inputs, ew, collect_input)


def agile_checkpoint_key(input_name):
    # No '/' in the key: Splunk 10.6.0.5 404s a by-id read of a KV _key with '://'.
    return "{}_start_time".format(input_name.replace("://", "__"))


def load_start(octopus, input_name, input_item):
    """Where this input resumes, as an aware UTC datetime.

    Each input has its own checkpoint. Before 1.1 every agile input shared
    one key, 'start_time', so a second input resumed from the first one's
    position and skipped its own range. The first input to run after an
    upgrade takes that shared position over, so an existing input carries
    on where it was.

    Checkpoints are saved as aware UTC ('2026-10-25T01:00:00Z'). Up to 1.2.0
    they were naive 'YYYY-MM-DD HH:MM:SS' in UTC (and requests went out as
    UTC since 1.1.11), so a naive value, and a start_date, is read as UTC.
    """
    key = agile_checkpoint_key(input_name)
    start_time = octopus.get_check_point(key)
    if not start_time:
        start_time = octopus.get_check_point(LEGACY_CHECKPOINT_KEY)
        if start_time:
            # Claim it: save it under this input's key and drop the shared
            # one, so an input added later starts from its own start_date.
            octopus.save_check_point(key, start_time)
            octopus.delete_check_point(LEGACY_CHECKPOINT_KEY)
            octopus.log_info(f"Carried over shared checkpoint start_time={start_time} for {input_name}")
    if not start_time:
        # start_date is optional (no default), so an input without one
        # starts at the beginning of today.
        start_time = input_item.get('start_date')
    if not start_time:
        return datetime.datetime.combine(datetime.datetime.now(datetime.timezone.utc).date(), datetime.time(0, 0),
                                         tzinfo=datetime.timezone.utc)
    return parse_checkpoint(start_time, naive="utc")


def collect_input(octopus, input_name, input_item, ew):
    """Fetch every published rate from the checkpoint onwards.

    The window is WINDOW_DAYS from the checkpoint and every page is
    followed. Rates are published up to 23:00 the next day, so the window
    normally ends in empty future slots; the checkpoint moves to the end of
    the newest slot written, and the next run starts exactly there. Before
    this the input reset its start to "now" after 16:00 and fetched the
    same day again on every run, writing each slot many times over.
    """
    rate_code = input_item['rate_code']
    start_dt = load_start(octopus, input_name, input_item)
    end_dt = start_dt + datetime.timedelta(days=WINDOW_DAYS)
    octopus.log_warning(f"start_time={start_dt}")
    url = "{}/v1/products/{}/electricity-tariffs/E-1R-{}-M/standard-unit-rates/?period_from={}&period_to={}".format(
        OCTOPUS_API_BASE, rate_code, rate_code, utc_iso(start_dt), utc_iso(end_dt))
    octopus.log_info(f"Getting rates for {start_dt} to {end_dt}")

    def fetch(page_url):
        octopus.log_debug(f"Getting url={page_url}")
        # Through the Proxy tab's proxy like every other collector (this used
        # to go direct whatever the Proxy tab said).
        response = octopus.send(page_url, "GET", verify=True, timeout=30)
        response.raise_for_status()
        return response.json()

    seen = set()
    newest_end = None
    pages = 0
    for page, rate in iter_pages(fetch, url, api_base=OCTOPUS_API_BASE):
        pages = page
        slot = rate.get('valid_from')
        if slot in seen:
            # A slot published between two page requests shifts the
            # newest-first pages by one, so one rate can appear twice.
            continue
        seen.add(slot)
        event = smi.Event(time=slot, host="localhost", index=input_item['index'],
                          source=input_name, sourcetype="octopusenergy:agile_rates",
                          data=json.dumps(rate), done=True, unbroken=True)
        ew.write_event(event)
        valid_to = rate.get('valid_to')
        if valid_to:
            end = parse_api_time(valid_to)
            if newest_end is None or end > newest_end:
                newest_end = end
    octopus.log_info(f"Wrote {len(seen)} rates from {pages} page(s)")
    if newest_end is not None:
        octopus.save_check_point(agile_checkpoint_key(input_name), utc_iso(newest_end))
