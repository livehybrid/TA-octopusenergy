import import_declare_test
from splunktaucclib.modinput_wrapper.base_modinput import BaseModInput
from splunktaucclib.splunk_aoblib.setup_util import Setup_Util
import splunk.Intersplunk as si
from solnlib import conf_manager
from splunklib import client as client
import json
from octopus_auth import kraken_login_input
from octopus_paging import utc_iso
from octopus_proxy import get_proxy_uri
import jwt
import time
import os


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


class OctopusModInput(BaseModInput):
    appName = "TA-octopusenergy"
    restPath = "ta_octopusenergy"

    @property
    def app(self):
        return self.appName

    def __init__(self, app_namespace, input_name, use_single_instance=False):
        super(OctopusModInput, self).__init__(app_namespace, input_name, False)

    def _get_proxy_uri(self):
        # Proxy tab -> proxy URL, with SOCKS remote DNS honoured (octopus_proxy).
        # Fails closed: settings that cannot be read, or a proxy that is
        # enabled but unusable, are logged and raised before any request.
        return get_proxy_uri(self)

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

    def collect_data(self, inputs, ew):
        pass

    def stream_events(self, inputs, ew):
        self.context_meta = inputs.metadata
        self.session_key = inputs.metadata['session_key']
        self.splunk_uri = inputs.metadata['server_uri']
        self.setup_util = Setup_Util(self.splunk_uri, self.session_key)
        self.collect_data(inputs,ew)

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
            rows = self.ckpt._collection_data.query(query=json.dumps({"_key": key}))
        except Exception as e:
            self.log_warning(f"Could not look up checkpoint {key} by query: {e}")
            return None
        if not rows:
            return None
        try:
            return json.loads(rows[0]["state"])
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def account_password(self):
        return self.account_config['account_password']

    def get_new_access_token(self):
        request = {
            'verify' : True,
            'timeout': 30,
            "headers" : {
                'Content-Type':  'application/json'
            },
            'payload' : {
                "operationName":"Login",
                "variables":{
                    "input":kraken_login_input(self.account, self.account_password)
                },
                "query":"mutation Login($input: ObtainJSONWebTokenInput!) { obtainKrakenToken(input: $input) { refreshExpiresIn refreshToken token } }"
            }
        }
        response = self.send_http_request(OCTOPUS_GRAPHQL_URL, "POST", **request)
        response_obj = response.json()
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

        request = {
            'verify' : True,
            'timeout' : 30,
            "headers" : {
                'authorization' : access_token,
                'Content-Type':  'application/json'
            },
            'payload' : {
                "operationName":"GetUser",
                "variables":{},
                "query":"query GetUser { viewer { id preferredName givenName email accounts { number } } }"
            }
        }
        response = self.send_http_request(OCTOPUS_GRAPHQL_URL, "POST", **request)
        return response.json()['data']

    def get_kracken_account_info(self, access_token=None):
        access_token = access_token if not access_token is None else self.account_config['access_token']
        request = {
            'verify' : True,
            'timeout' : 30,
            "headers" : {
                'authorization' : access_token,
                'Content-Type':  'application/json'
            },
            'payload' : {
                "operationName":"GetAccountInfo",
                "variables":{
                    "accountNumber":self.account_config['account_number'],
                    "propertiesActiveFrom":None
                },
                "query":"query GetAccountInfo($accountNumber: String!, $propertiesActiveFrom: DateTime) { account(accountNumber: $accountNumber) { accountType status number balance billingName canRequestRefund canRenewTariff projectedBalance shouldReviewPayments recommendedBalanceAdjustment ledgers { ledgerType balance } maximumRefund { amount reasonToRecommendAmount recommendedBalance } activeReferralSchemes { domestic { canBeReferred referralUrl referralDisplayUrl combinedRewardAmount referrerRewardAmount referredRewardAmount } business { canBeReferred referralUrl referralDisplayUrl combinedRewardAmount referrerRewardAmount referredRewardAmount } } paymentSchedules(first: 1, canCreatePayment: true) { edges { node { id paymentAmount paymentDay validTo validFrom isVariablePaymentAmount isPaymentHoliday reason totalDebtAmount } } } bills(first: 1, includeBillsWithoutPDF: false) { edges { node { id billType fromDate toDate issuedDate temporaryUrl } } } payments(first: 1) { edges { node { id amount paymentDate transactionType } } } properties(activeFrom: $propertiesActiveFrom) { id address postcode occupancyPeriods { effectiveFrom effectiveTo } coordinates { latitude longitude } smartDeviceNetworks { smartDevices { model deviceId status type paymentMode importElectricityMeter { id meterPoint { mpan } serialNumber installationDate consumptionUnits } gasMeter { meterPoint { mprn } id serialNumber installationDate consumptionUnits } } } electricityMeterPoints { __typename mpan id gspGroupId meters(includeInactive: false) { id serialNumber makeAndType meterType importMeter { id } smartDevices { paymentMode deviceId } prepayLedgers { creditLedger { currentBalance } debtLedger { currentBalance } } } agreements { id validFrom validTo tariff { __typename ... on TariffType { standingCharge preVatStandingCharge displayName fullName } ... on StandardTariff { unitRate preVatUnitRate } ... on DayNightTariff { dayRate preVatDayRate nightRate preVatNightRate } ... on HalfHourlyTariff { unitRates { value validFrom validTo } } } } enrolment { status supplyStartDate switchStartDate previousSupplier } smartStartDate smartTariffOnboarding { id lastUpdated latestStatus latestTermsStatus } status } gasMeterPoints { __typename mprn id meters { id serialNumber smartDevices { paymentMode deviceId } prepayLedgers { creditLedger { currentBalance } debtLedger { currentBalance } } } agreements { id validFrom validTo tariff { displayName fullName unitRate preVatUnitRate standingCharge preVatStandingCharge } } enrolment { status supplyStartDate switchStartDate previousSupplier } smartStartDate status } } } }"
            }
        }
        response = self.send_http_request(OCTOPUS_GRAPHQL_URL, "POST", **request)
        return response.json()['data']


    def get_live_usage(self,start_date="2023-04-04T20:09:56.930Z", end_date="2023-04-04T20:14:56.930Z"):

        request = {
            'verify' : True,
            'timeout' : 30,
            "headers" : {
                'authorization' : self.account_config['access_token'],
                'Content-Type':  'application/json'
            },
            'payload' : {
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
            }
        }
        try:
            response = self.send_http_request(OCTOPUS_GRAPHQL_URL, "POST", **request)
            jsonResp = response.json()
            if jsonResp and 'data' in jsonResp and 'smartMeterTelemetry' in jsonResp['data'] and jsonResp['data']['smartMeterTelemetry']:
                for resp in jsonResp['data']['smartMeterTelemetry']:
                    yield resp
            else:
                if 'errors' in jsonResp:
                    for error in jsonResp['errors']:
                        if 'Too many requests' in error['message']:
                            self.log_error("Too many requests to Octopus Energy API - Exiting")
                            exit()
                self.log_critical("No smartMeterTelemetry data received")
                self.log_warning(response.content)
        except(Exception) as e:
            import traceback
            import sys
            self.log_critical(traceback.format_exc())
            # or
            self.log_critical(sys.exc_info()[2])
            exc_type, exc_obj, exc_tb = sys.exc_info()
            fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
            self.log_critical(exc_type)
            self.log_critical(fname)
            self.log_critical(exc_tb.tb_lineno)

    def get_dispatches(self, type="planned"):

        request = {
            'verify' : True,
            'timeout' : 30,
            "headers" : {
                'authorization' : self.account_config['access_token'],
                'Content-Type':  'application/json'
            },
            'payload' : {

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
            }
        }

        try:
            response = self.send_http_request(OCTOPUS_GRAPHQL_URL, "POST", **request)
            jsonResp = response.json()
            if 'data' in jsonResp and f"{type}Dispatches" in jsonResp['data']:
                for resp in jsonResp['data'][f"{type}Dispatches"]:
                    yield resp
            else:
                self.log_info(f"No {type}Dispatches data received")
        except(Exception) as e:
            import traceback
            import sys
            self.log_critical(traceback.format_exc())
            # or
            self.log_critical(sys.exc_info()[2])
            exc_type, exc_obj, exc_tb = sys.exc_info()
            fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
            self.log_critical(exc_type)
            self.log_critical(fname)
            self.log_critical(exc_tb.tb_lineno)

    def get_account_config(self):
        accountName = self.account
        account_cfm = conf_manager.ConfManager(
            self.session_key,
            self.appName,
            realm=f"__REST_CREDENTIAL__#{self.appName}#configs/conf-{self.restPath}_account"
        )

        # Check if account is empty
        if not accountName:  # pylint: disable=E1101
            si.generateErrorResults("Enter OctopusEnergy account name.")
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

    def get(self, accountName, url):
        self.account = accountName
        access_token = self.get_access_token()
        request = {
            'verify' : True,
            'timeout' : 30,
            "headers" : {
                'Authorization': 'Bearer ' + access_token,
                'Content-Type':  'application/json'
            }
        }
        response = self.send_http_request(url, "GET", **request)
        try:
            response.raise_for_status()
        except:
            uri = f"{self.splunk_uri}/services/messages/new"
            headers = {}
            headers['Authorization'] = 'Splunk ' + self.session_key
            data ={'name':"OctopusEnergy App",'value':"Unable to renew auth token",'severity':"warn"}
            message_req = {
                "headers":headers,
                "payload":data,
                "verify":False
            }
            r = self.send_http_request(uri,"POST", headers=headers, payload=data, verify=True, timeout=30)
            if r.status_code<300:
                self.log_info("Logged message to UI")
            else:
                self.log_info(f"Resp from message API - status_code={r.status_code}")
            # {"error":"invalid bearer token"}
            self.log_warning("Error from API")
        return response
