"""live_readings input (globalConfig.json inputHelperModule; ucc-gen
generates bin/live_readings.py, which calls validate_input and stream_events
here)."""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import datetime
import json

from splunklib import modularinput as smi

from octopus_modinput import run_inputs
from octopus_paging import parse_api_time
from octopus_proxy import ProxySettingsError

INPUT_TYPE = "live_readings"


def validate_input(definition: smi.ValidationDefinition):
    return


def stream_events(inputs: smi.InputDefinition, ew: smi.EventWriter):
    run_inputs(INPUT_TYPE, inputs, ew, collect_input)


def collect_input(octopus, input_name, input_item, ew):
    try:
        octopus.set_meter(input_item['meter'])
        octopus.load_account(account_name=input_item['account'])
        meter_type = octopus.meter_type
        checkpoint_key = octopus.input_checkpoint_key(input_name)
        start_time = octopus.get_input_check_point(input_name)
        # Everything is aware UTC. The first run used to start from a
        # naive local time, so when its window held no telemetry (a
        # Home Mini that was offline or newly fitted) the checkpoint was
        # saved with no offset, which the strict '%z' parse here then
        # rejected on every later run: the input never collected again.
        # parse_api_time takes a value with or without an offset, so an
        # input already stuck that way recovers.
        if not start_time:
            start_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=48)
            octopus.log_info(f"setting start_time={start_time}")
        else:
            start_dt = parse_api_time(start_time) + datetime.timedelta(seconds=10)

        now = datetime.datetime.now(datetime.timezone.utc)
        end_dt = start_dt + datetime.timedelta(hours=3)

        if end_dt < start_dt:
            octopus.log_info("Not running as start time is later than end time")
            exit(0)

        octopus.log_info(f"Setting start_dt={start_dt}")
        if end_dt > now:
            end_dt = now

        if end_dt-start_dt == 0:
            octopus.log_info("Nothing to do!")
            exit(0)

        r_json = octopus.get_live_usage(start_date=start_dt, end_date=end_dt)
        last_reading_time = False
        if r_json:
            for reading in r_json:
                reading['consumption'] = int(float(reading['consumption']))
                event = smi.Event(time=reading['readAt'], host="localhost", index=input_item['index'],
                                  source=input_name, sourcetype=f"octopusenergy:live_meter_reading:{meter_type}",
                                  data=json.dumps(reading), done=True, unbroken=True)
                ew.write_event(event)
                last_reading_time = reading['readAt']
            if not last_reading_time:
                last_reading_time = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            octopus.log_info(f"Setting checkpoint to {last_reading_time}")
            octopus.save_check_point(checkpoint_key, str(last_reading_time))
    except ProxySettingsError:
        raise  # logged once already
    except(Exception) as e:
        octopus.log_warning(e)
