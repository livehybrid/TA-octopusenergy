"""What every Octopus collector and the Meter dropdown's handler share.

One OctopusInput per run (or per handler request): the Octopus account, an
HTTP session through Configuration > Proxy, logging and checkpoints. Up to 1.1
this was a splunktaucclib BaseModInput subclass (the Add-on Builder layer);
the inputs are now ucc-gen generated splunklib modularinput Scripts
(globalConfig.json inputHelperModule) and nothing here uses splunktaucclib.

Kept exactly as BaseModInput had them, so an upgrade is seamless:
- log files TA-octopusenergy_<input type>.log (the root logger, through
  solnlib's Logs.set_context, as BaseModInput set it up);
- checkpoints in the KV store collection TA_octopusenergy_checkpointer
  (solnlib KVStoreCheckpointer "TA-octopusenergy_checkpointer"), same keys,
  same JSON state;
- the account entry read and its tokens written back through solnlib's
  ConfManager with the account realm, as before.

HTTP goes through one requests Session per run, built the way splunktaucclib's
send_http_request built it (3 retries per adapter, the proxy for http and
https on every request, the caller's verify and timeout). The proxy is read
with solnlib's get_proxy_dict and fails closed (octopus_proxy): settings that
cannot be read, or a proxy that is enabled but unusable, are logged once and
raised before the first request.
"""
import import_declare_test  # noqa: F401  (puts the app's lib/ on sys.path)

import json
import logging
import os
import re
import time

import jwt
import requests
from requests.adapters import HTTPAdapter
from solnlib import conf_manager, log, utils
from solnlib.modular_input import checkpointer
from solnlib.splunk_rest_client import SplunkRestClient

from octopus_auth import kraken_login_input
from octopus_paging import utc_iso
from octopus_proxy import ProxySettingsError, get_proxy_uri

APP = "TA-octopusenergy"
REST_ROOT = "ta_octopusenergy"
SETTINGS_CONF = REST_ROOT + "_settings"
# BaseModInput named the checkpointer "<app>_checkpointer"; solnlib stores it
# as TA_octopusenergy_checkpointer (non-word characters become '_').
CHECKPOINT_COLLECTION = APP + "_checkpointer"
LOG_LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
              "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}


def _resolve_api_base():
    """Base URL for the Octopus (Kraken) API.

    Resolution order (production is unaffected — both overrides are absent in a
    normal install, so it falls through to the real API):
      1. OCTOPUS_API_BASE env var (e.g. an enterprise API gateway).
      2. a `local/octopus_api_base` file in the app. splunkd does not reliably
         pass env vars to modular-input processes, so the integration harness
         writes this file to point the collectors at a mock Kraken upstream.
      3. the real Octopus API.
    """
    env = os.environ.get("OCTOPUS_API_BASE")
    if env:
        return env.rstrip("/")
    override = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "local", "octopus_api_base")
    try:
        with open(override) as fh:
            val = fh.read().strip()
        if val:
            return val.rstrip("/")
    except OSError:
        pass
    return "https://api.octopus.energy"


OCTOPUS_API_BASE = _resolve_api_base()
OCTOPUS_GRAPHQL_URL = f"{OCTOPUS_API_BASE}/v1/graphql/"

_log_files = set()


# The meter-point URL carries the MPAN/MPRN and the meter serial, which
# identify a home. Wherever one reaches a log line (the request line, a
# requests error that quotes it, a traceback) only the last 4 characters stay.
_METER_PATH = re.compile(r"(/(?:electricity|gas)-meter-points/)([^/\s?#\"'<>]+)(/meters/)([^/\s?#\"'<>]+)")


def mask_id(value):
    value = str(value)
    return "*" * max(len(value) - 4, 0) + value[-4:]


def mask_meter_ids(text):
    return _METER_PATH.sub(lambda m: m.group(1) + mask_id(m.group(2)) + m.group(3) + mask_id(m.group(4)), str(text))


class MeterIdFilter(logging.Filter):
    """Masks meter identifiers in the message and the traceback of every record
    the handler writes, whichever logger it came from (requests and urllib3
    log the same URL at DEBUG)."""

    def filter(self, record):
        try:
            text = record.getMessage()
            masked = mask_meter_ids(text)
            if masked != text:
                record.msg, record.args = masked, None
            if record.exc_info:
                if not record.exc_text:
                    record.exc_text = logging.Formatter().formatException(record.exc_info)
                record.exc_text = mask_meter_ids(record.exc_text)
        except Exception:
            pass
        return True


def setup_logging(name):
    """The root logger to TA-octopusenergy_<name>.log, as BaseModInput did,
    once per process (a persistent REST handler process serves many requests)."""
    if name not in _log_files:
        log.Logs.set_context(namespace=APP, root_logger_log_file=name)
        _log_files.add(name)
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, MeterIdFilter) for f in handler.filters):
            handler.addFilter(MeterIdFilter())
    return root


class OctopusInput:
    appName = APP
    restPath = REST_ROOT
    SETTINGS_CONF = SETTINGS_CONF

    def __init__(self, input_type, session_key, splunk_uri=None):
        self.input_type = input_type
        self.session_key = session_key
        self.splunk_uri = splunk_uri
        self.logger = setup_logging(input_type)
        self.account = None
        self._http = None
        self._proxies = None
        self._proxy_error = None
        self._ckpt = None

    @property
    def app(self):
        return self.appName

    def get_app_name(self):
        return self.appName

    # --- logging
    def set_log_level_from_settings(self):
        level = conf_manager.get_log_level(
            logger=self.logger, session_key=self.session_key, app_name=APP, conf_name=SETTINGS_CONF)
        self.logger.setLevel(LOG_LEVELS.get(str(level or "").strip().upper(), logging.INFO))

    def log_debug(self, msg):
        self.logger.debug(msg)

    def log_info(self, msg):
        self.logger.info(msg)

    def log_warning(self, msg):
        self.logger.warning(msg)

    def log_error(self, msg):
        self.logger.error(msg)

    def log_critical(self, msg):
        self.logger.critical(msg)

    # --- HTTP
    def http(self):
        """The run's requests Session. The proxy is read once; a refusal is
        logged once (by get_proxy_uri) and raised again on every later call
        without being logged again, and no request is ever sent."""
        if self._proxy_error is not None:
            raise self._proxy_error
        if self._http is None:
            try:
                proxy = get_proxy_uri(self)
            except ProxySettingsError as e:
                self._proxy_error = e
                raise
            session = requests.Session()
            session.mount("http://", HTTPAdapter(max_retries=3))
            session.mount("https://", HTTPAdapter(max_retries=3))
            self._proxies = {"http": proxy, "https": proxy} if proxy else None
            self._http = session
        return self._http

    def send(self, url, method, headers=None, payload=None, verify=True, timeout=30):
        """One request through the run's session (and proxy, if one is set)."""
        session = self.http()
        kwargs = {"verify": verify, "timeout": timeout}
        if headers:
            kwargs["headers"] = headers
        if payload:
            if isinstance(payload, (dict, list)):
                kwargs["json"] = payload
            else:
                kwargs["data"] = str(payload)
        if self._proxies:
            kwargs["proxies"] = self._proxies
        return session.request(method, url, **kwargs)

    def graphql(self, payload, access_token=None):
        """POST a GraphQL operation; the decoded body. Errors are raised, not logged."""
        headers = {'Content-Type': 'application/json'}
        if access_token:
            headers['authorization'] = access_token
        response = self.send(OCTOPUS_GRAPHQL_URL, "POST", headers=headers, payload=payload, verify=True,
                             timeout=30)
        try:
            return response.json()
        except ValueError:
            raise RuntimeError(f"Octopus GraphQL {payload.get('operationName')} answered HTTP "
                               f"{response.status_code} with a body that is not JSON") from None

    # --- checkpoints
    def _splunkd(self):
        if not self.splunk_uri:
            return {}
        scheme, host, port = utils.extract_http_scheme_host_port(self.splunk_uri)
        return {"scheme": scheme, "host": host, "port": port}

    def _checkpointer(self):
        if self._ckpt is None:
            self._ckpt = checkpointer.KVStoreCheckpointer(
                CHECKPOINT_COLLECTION, self.session_key, APP, **self._splunkd())
        return self._ckpt

    def get_check_point(self, key):
        return self._checkpointer().get(key)

    def save_check_point(self, key, state):
        self._checkpointer().update(key, state)

    def delete_check_point(self, key):
        self._checkpointer().delete(key)

    def input_checkpoint_key(self, input_name, suffix="start_time"):
        """KV store checkpoint key for an input, with no '/' in it.

        Splunk 10.6.0.5 answers 404 when a KV store document whose _key contains
        '://' is read by id, although the write succeeds and a query finds it.
        Keys like 'meter_readings://X_start_time' were therefore saved but never
        read back, and every run started again from 2020.
        """
        return "{}_{}".format(input_name.replace("://", "__"), suffix)

    def get_input_check_point(self, input_name, suffix="start_time"):
        state = self.get_check_point(self.input_checkpoint_key(input_name, suffix))
        if state is None:
            # Carry over a position saved under the old key. Read it by query,
            # because a by-id read of that key is what fails.
            state = self._query_check_point("{}_{}".format(input_name, suffix))
            if state is not None:
                self.log_info(f"Carried over checkpoint {input_name}_{suffix}={state}")
        return state

    def _query_check_point(self, key):
        try:
            collection = SplunkRestClient(self.session_key, APP, owner="nobody", **self._splunkd()).kvstore[
                CHECKPOINT_COLLECTION.replace("-", "_")]
            rows = collection.data.query(query=json.dumps({"_key": key}))
        except Exception as e:
            self.log_warning(f"Could not look up checkpoint {key} by query: {e}")
            return None
        if not rows:
            return None
        try:
            return json.loads(rows[0]["state"])
        except (KeyError, TypeError, ValueError):
            return None

    # --- the Octopus account
    def get_kracken_meters(self):
        account_info = self.get_kracken_account_info()
        meters = {
            "Gas":[],
            "Electric":[]
        }
        for kraken_electric_mpan in account_info['account']['properties'][0]['electricityMeterPoints']:
            electric_mpan = kraken_electric_mpan['mpan']
            for kraken_electric_meter in kraken_electric_mpan['meters']:
                meters["Electric"].append({
                    "mpan":electric_mpan,
                    "serial":kraken_electric_meter['serialNumber'],
                    "mac":kraken_electric_meter["smartDevices"][0]["deviceId"]
                })

        for kraken_gas_mpan in account_info['account']['properties'][0]['gasMeterPoints']:
            gas_mprn = kraken_gas_mpan['mprn']
            for kraken_gas_meter in kraken_gas_mpan['meters']:
                meters["Gas"].append({
                    "mpan":gas_mprn,
                    "serial":kraken_gas_meter['serialNumber'],
                    "mac":kraken_gas_meter["smartDevices"][0]["deviceId"]
                })
        return meters

    def load_account(self, account_name=None):
        if account_name:
            self.account = account_name

        self.account_config = self.get_account_config()

        # Reuse the stored access token until it expires. This used to test for
        # 'access_key', a field no account has, so every run logged in again.
        token = self.account_config.get('access_token') or ""
        if token and token not in ("******", "********"):
            try:
                self.check_token_validity()
                return
            except jwt.exceptions.DecodeError:
                self.log_warning(f"Stored access token for account={self.account} is not a JWT; logging in again")
        self.get_new_access_token()
        self.account_config = self.get_account_config()

    def set_meter(self, meter_def):
        """
        <type>#<mpan>#<serial>#<mac>
        """
        self.meter_type, self.meter_mpan, self.meter_serial, self.meter_mac = meter_def.split("#")

    @property
    def account_password(self):
        return self.account_config['account_password']

    def get_new_access_token(self):
        response_obj = self.graphql({
            "operationName":"Login",
            "variables":{
                "input":kraken_login_input(self.account, self.account_password)
            },
            "query":"mutation Login($input: ObtainJSONWebTokenInput!) { obtainKrakenToken(input: $input) { refreshExpiresIn refreshToken token } }"
        })
        # Kraken signals auth failure as {"data": null, "errors": [...]} with
        # HTTP 200 — surface the reason instead of crashing on the null.
        token_payload = (response_obj.get('data') or {}).get('obtainKrakenToken')
        if not token_payload:
            errors = "; ".join(
                e.get('message', 'unknown') for e in (response_obj.get('errors') or [])
            ) or "no error detail returned"
            self.log_error(
                f"Octopus login failed for account={self.account}: {errors}. "
                "The stored account password/API key is likely stale — update it "
                "in the add-on's Configuration page."
            )
            raise RuntimeError(f"Octopus obtainKrakenToken failed: {errors}")
        refresh_token = token_payload['refreshToken']
        refreshExpiresIn = token_payload['refreshExpiresIn']
        access_token = token_payload['token']
        self.log_info(f"New token for account={self.account} refreshExpiresIn={refreshExpiresIn}")
        temp_account_conf = self.account_conf.get(self.account)
        try:
            del(temp_account_conf['eai:access'])
            del(temp_account_conf['disabled'])
        except:
            pass

        if 'account_number' not in temp_account_conf:
            self.log_info(f"Setting account_number for account={self.account}")
            temp_account_conf['account_number'] = self.get_kracken_user(access_token=access_token)['viewer']['accounts'][0]['number']

        temp_account_conf['access_token'] = access_token
        temp_account_conf['refresh_token'] = refresh_token
        self.account_conf.update(
            self.account,
            temp_account_conf,
            ["access_token","refresh_token","account_password"]
        )

        return response_obj

    def get_kracken_user(self, access_token=None):
        access_token = access_token if not access_token is None else self.account_config['access_token']
        return self.graphql({
            "operationName":"GetUser",
            "variables":{},
            "query":"query GetUser { viewer { id preferredName givenName email accounts { number } } }"
        }, access_token=access_token)['data']

    def get_kracken_account_info(self, access_token=None):
        access_token = access_token if not access_token is None else self.account_config['access_token']
        return self.graphql({
            "operationName":"GetAccountInfo",
            "variables":{
                "accountNumber":self.account_config['account_number'],
                "propertiesActiveFrom":None
            },
            "query":ACCOUNT_INFO_QUERY
        }, access_token=access_token)['data']

    def get_live_usage(self,start_date="2023-04-04T20:09:56.930Z", end_date="2023-04-04T20:14:56.930Z"):
        """Telemetry readings, yielded. A failed request is raised to the
        caller (it used to be swallowed here with a traceback per request)."""
        jsonResp = self.graphql({
            "operationName":"GetSmartMeterTelemetry",
            "variables":{
                "deviceID": self.meter_mac,
                # Explicit UTC: a bare time was read in the server's zone.
                "startDate": utc_iso(start_date),
                "endDate": utc_iso(end_date),
                "grouping":"TEN_SECONDS"
            },
            "query":"""
                    query GetSmartMeterTelemetry($deviceID: String!, $startDate: DateTime!, $endDate: DateTime!, $grouping: TelemetryGrouping!) {
                        smartMeterTelemetry(deviceId: $deviceID, start: $startDate, end: $endDate, grouping: $grouping) {
                            readAt consumption demand
                        }
                    }"""
        }, access_token=self.account_config['access_token'])
        telemetry = ((jsonResp or {}).get('data') or {}).get('smartMeterTelemetry')
        if telemetry:
            for resp in telemetry:
                yield resp
        else:
            for error in (jsonResp or {}).get('errors') or []:
                if 'Too many requests' in (error.get('message') or ''):
                    self.log_error("Too many requests to Octopus Energy API - Exiting")
                    exit()
            self.log_critical("No smartMeterTelemetry data received")
            self.log_warning(json.dumps(jsonResp))

    def get_dispatches(self, type="planned"):
        """Planned or completed dispatches, yielded. A failed request is raised
        to the caller (it used to be swallowed here with a traceback)."""
        jsonResp = self.graphql({
            "operationName":f"{type}Dispatches",
            "variables":{
                "accountNumber":self.account_config['account_number']
            },
            "query":f"""
                    query {type}Dispatches($accountNumber: String!) {{
                        {type}Dispatches(accountNumber: $accountNumber) {{
                            startDt, endDt
                        }}
                    }}"""
        }, access_token=self.account_config['access_token'])
        data = (jsonResp or {}).get('data') or {}
        if f"{type}Dispatches" in data:
            for resp in data[f"{type}Dispatches"] or []:
                yield resp
        else:
            self.log_info(f"No {type}Dispatches data received")

    def get_account_config(self):
        accountName = self.account
        account_cfm = conf_manager.ConfManager(
            self.session_key,
            self.appName,
            realm=f"__REST_CREDENTIAL__#{self.appName}#configs/conf-{self.restPath}_account"
        )

        # Check if account is empty
        if not accountName:  # pylint: disable=E1101
            raise Exception(
                "Account name cannot be empty. Enter a configured account name or "
                "create new account by going to Configuration page of the Add-on."
            )
        # Get account details

        self.log_info("Getting details for account '{}'".format(accountName) )
        self.account_conf = account_cfm.get_conf(
            f"{self.restPath}_account"
        )
        account_details = self.account_conf.get(accountName)

        return account_details

    def check_token_validity(self):
        #  Check that the access_token is valid
        decoded_jwt = jwt.decode(self.account_config['access_token'], options={"verify_signature": False})
        access_token_expiry = decoded_jwt['exp']
        if int(access_token_expiry) < int(time.time()):
            self.log_warning(f"Access token for account {self.account} has expired")
            new_creds = self.get_new_access_token()
            self.account_config['access_token'] = new_creds['data']['obtainKrakenToken']['token']
        else:
            self.log_debug("Access token has not expired")


def run_inputs(input_type, inputs, ew, collect):
    """stream_events for every Octopus input: one OctopusInput per stanza, and
    collect(octopus, input_name, input_item, ew) does the work. A refused
    proxy has been logged once already; anything else is logged once, with
    its traceback. Either ends that stanza's run and the next one goes on."""
    for input_name, input_item in inputs.inputs.items():
        octopus = OctopusInput(input_type, inputs.metadata["session_key"], inputs.metadata.get("server_uri"))
        try:
            octopus.set_log_level_from_settings()
            collect(octopus, input_name, input_item, ew)
        except ProxySettingsError:
            pass
        except Exception as e:
            octopus.logger.exception(f"input={input_name} run failed: {e}")


ACCOUNT_INFO_QUERY = "query GetAccountInfo($accountNumber: String!, $propertiesActiveFrom: DateTime) { account(accountNumber: $accountNumber) { accountType status number balance billingName canRequestRefund canRenewTariff projectedBalance shouldReviewPayments recommendedBalanceAdjustment ledgers { ledgerType balance } maximumRefund { amount reasonToRecommendAmount recommendedBalance } activeReferralSchemes { domestic { canBeReferred referralUrl referralDisplayUrl combinedRewardAmount referrerRewardAmount referredRewardAmount } business { canBeReferred referralUrl referralDisplayUrl combinedRewardAmount referrerRewardAmount referredRewardAmount } } paymentSchedules(first: 1, canCreatePayment: true) { edges { node { id paymentAmount paymentDay validTo validFrom isVariablePaymentAmount isPaymentHoliday reason totalDebtAmount } } } bills(first: 1, includeBillsWithoutPDF: false) { edges { node { id billType fromDate toDate issuedDate temporaryUrl } } } payments(first: 1) { edges { node { id amount paymentDate transactionType } } } properties(activeFrom: $propertiesActiveFrom) { id address postcode occupancyPeriods { effectiveFrom effectiveTo } coordinates { latitude longitude } smartDeviceNetworks { smartDevices { model deviceId status type paymentMode importElectricityMeter { id meterPoint { mpan } serialNumber installationDate consumptionUnits } gasMeter { meterPoint { mprn } id serialNumber installationDate consumptionUnits } } } electricityMeterPoints { __typename mpan id gspGroupId meters(includeInactive: false) { id serialNumber makeAndType meterType importMeter { id } smartDevices { paymentMode deviceId } prepayLedgers { creditLedger { currentBalance } debtLedger { currentBalance } } } agreements { id validFrom validTo tariff { __typename ... on TariffType { standingCharge preVatStandingCharge displayName fullName } ... on StandardTariff { unitRate preVatUnitRate } ... on DayNightTariff { dayRate preVatDayRate nightRate preVatNightRate } ... on HalfHourlyTariff { unitRates { value validFrom validTo } } } } enrolment { status supplyStartDate switchStartDate previousSupplier } smartStartDate smartTariffOnboarding { id lastUpdated latestStatus latestTermsStatus } status } gasMeterPoints { __typename mprn id meters { id serialNumber smartDevices { paymentMode deviceId } prepayLedgers { creditLedger { currentBalance } debtLedger { currentBalance } } } agreements { id validFrom validTo tariff { displayName fullName unitRate preVatUnitRate standingCharge preVatStandingCharge } } enrolment { status supplyStartDate switchStartDate previousSupplier } smartStartDate status } } } }"
