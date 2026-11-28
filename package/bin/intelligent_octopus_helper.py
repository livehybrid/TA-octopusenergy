"""intelligent_octopus input (globalConfig.json inputHelperModule; ucc-gen
generates bin/intelligent_octopus.py, which calls validate_input and
stream_events here)."""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import datetime
import json

from splunklib import modularinput as smi

from octopus_modinput import run_inputs

INPUT_TYPE = "intelligent_octopus"


def validate_input(definition: smi.ValidationDefinition):
    return


def stream_events(inputs: smi.InputDefinition, ew: smi.EventWriter):
    run_inputs(INPUT_TYPE, inputs, ew, collect_input)


def collect_input(octopus, input_name, input_item, ew):
    octopus.load_account(account_name=input_item['account'])
    for type in ["planned","completed"]:
        octopus.log_warning(f"Getting {type}")
        r_json = octopus.get_dispatches(type=type)

        if r_json:
            for reading in r_json:
                octopus.log_warning(reading)
                event = smi.Event(time=datetime.datetime.now(), host="localhost", index=input_item['index'],
                                  source=input_name, sourcetype=f"octopusenergy:io:{type}dispatch",
                                  data=json.dumps(reading), done=True, unbroken=True)
                ew.write_event(event)
