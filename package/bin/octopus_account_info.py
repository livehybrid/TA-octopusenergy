"""REST handler behind the input form's Meter dropdown
(/ta_octopusenergy_account_info?account=<name>): lists the account's meters.

It calls the Octopus API like the collectors do (octopus_modinput.OctopusInput:
through Configuration > Proxy, failing closed with the refusal as the
request's error) and logs to TA-octopusenergy_AccountInfo.log, as before.
"""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import logging

import splunk.admin as admin
import splunk.clilib.cli_common as scc

from octopus_modinput import OctopusInput

APPNAME = "TA-octopusenergy"
FIELDS = ["account"]


class OctopusAccountInfo(admin.MConfigHandler):

    def setup(self):
        for arg in FIELDS:
            self.supportedArgs.addOptArg(arg)

    @staticmethod
    def validate_params(must_params, opt_params, **params):
        pass

    def handleList(self, confInfo):
        if not self.callerArgs or not self.callerArgs.get("account"):
            logging.getLogger().error("Missing OctopusEnergy credentials")
            raise Exception("Missing OctopusEnergy credentials")

        octopus = OctopusInput("AccountInfo", self.getSessionKey(), scc.getMgmtUri())
        octopus.load_account(account_name=self.callerArgs["account"][0])
        meters = octopus.get_kracken_meters()
        for meterType in meters:
            for meter in meters[meterType]:
                confInfo[f"{meterType}#{meter['mpan']}#{meter['serial']}#{meter['mac']}"]["metername"] = f"{meterType} - {meter['serial']}"
        return


if __name__ == "__main__":
    admin.init(OctopusAccountInfo, admin.CONTEXT_APP_AND_USER)
