"""MQTT token refresh when Stellantis rejects the refresh token, the OTP code or both."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stellantis_vehicles.client.psa.client import StellantisOauth, StellantisVehicles
from custom_components.stellantis_vehicles.client.psa.const import MQTT_REJECTED_RETRY_DELAYS
from custom_components.stellantis_vehicles.client.psa.otp.otp import ConfigException
from custom_components.stellantis_vehicles.const import DOMAIN, FIELD_REMOTE_COMMANDS, INTEGRATION_VERSION
from custom_components.stellantis_vehicles.exceptions import CommunicationError, RateLimitException


class Cloud:
    """ The MQTT token endpoint: what each grant gets back. """
    def __init__(self):
        self.refresh_ok = True
        self.otp_ok = True
        self.otp_error = None
        self.grants = []
        self.headers = None

    async def otp_code(self):
        if self.otp_error:
            raise self.otp_error
        return "otp"

    async def http(self, url, method, headers=None, params=None, json_data=None, *args, **kwargs):
        grant = json_data["grant_type"]
        self.grants.append(grant)
        self.headers = headers
        await asyncio.sleep(0)
        if not (self.refresh_ok if grant == "refresh_token" else self.otp_ok):
            raise ConfigEntryAuthFailed("invalid_grant - grant is invalid")
        if grant == "refresh_token":
            return {"access_token": "m1", "expires_in": 900}
        return {"access_token": "m-otp", "refresh_token": "mr-otp", "expires_in": 900}


@pytest.fixture
def make(hass):
    clients = []

    def _make(refresh_token_days=2):
        hass.config.components.update({"frontend", "http", "webhook"})
        now = dt_util.utcnow()
        data = {
            "mobile_app": "MyOpel", "country_code": "DE", "customer_id": "AP-1", FIELD_REMOTE_COMMANDS: True,
            "oauth": {"access_token": "a0", "refresh_token": "r0", "expires_in": (now + timedelta(hours=1)).isoformat()},
            "mqtt": {"access_token": "m0", "refresh_token": "mr0", "expires_in": (now + timedelta(minutes=1)).isoformat(),
                     "refresh_token_expires_at": (now + timedelta(days=refresh_token_days)).isoformat()},
        }
        entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id="AP-1_MyOpel_DE", data=data)
        entry.add_to_hass(hass)
        sv = StellantisVehicles(hass)
        sv.set_mobile_app("MyOpel", "DE")
        sv.save_config(data)
        sv.set_entry(entry)
        sv.otp = object()
        cloud = Cloud()
        sv.get_otp_code = cloud.otp_code
        sv.make_http_request = cloud.http
        clients.append(sv)
        return sv, entry, cloud

    yield _make
    for sv in clients:
        sv.reset_scheduled_tokens()


def _reauths(hass):
    return [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["context"]["source"] == "reauth"]


async def test_rejected_refresh_token_is_replaced_with_an_otp(hass, make):
    sv, entry, cloud = make()
    cloud.refresh_ok = False
    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()
    assert cloud.grants == ["refresh_token", "password"]
    assert entry.data["mqtt"]["refresh_token"] == "mr-otp"
    assert entry.data[FIELD_REMOTE_COMMANDS] is True and not _reauths(hass)
    assert cloud.headers["client_secret"] == sv.get_config("client_secret") and "{#" not in cloud.headers["client_secret"]


async def test_refusals_are_retried_slowly_whoever_asks(hass, make):
    sv, entry, cloud = make()
    cloud.refresh_ok = cloud.otp_ok = False
    # A timer, a command and a dropped connection at once: one attempt.
    await asyncio.gather(*(sv.scheduled_mqtt_token_refresh(force=True) for _ in range(3)))
    assert cloud.grants == ["refresh_token", "password"]
    assert sv._mqtt_token_scheduled is not None and entry.data[FIELD_REMOTE_COMMANDS] is True and not _reauths(hass)
    with pytest.raises(CommunicationError, match="next retry"):
        await sv.send_mqtt_message("/VehCharge/state", {}, {"vin": "V"})
    assert len(cloud.grants) == 2
    # A token restart (reload of the timers) keeps the pending retry.
    sv.reset_scheduled_mqtt_token()
    await sv.scheduled_mqtt_token_refresh()
    assert sv._mqtt_token_scheduled is not None and len(cloud.grants) == 2

    cloud.otp_ok = True
    sv._mqtt_rejected_until = dt_util.utcnow()
    await sv.scheduled_mqtt_token_refresh()
    assert entry.data["mqtt"]["access_token"] == "m-otp"
    assert (sv._mqtt_rejected, sv._mqtt_rejected_until) == (0, None)


async def test_gives_up_after_the_retries_and_asks_for_the_sms_only(hass, make):
    sv, entry, cloud = make()
    cloud.refresh_ok = cloud.otp_ok = False
    for _ in MQTT_REJECTED_RETRY_DELAYS:
        await sv.scheduled_mqtt_token_refresh()
        assert entry.data[FIELD_REMOTE_COMMANDS] is True
        sv._mqtt_rejected_until = dt_util.utcnow()
    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()
    assert cloud.grants.count("password") == 4
    assert entry.data[FIELD_REMOTE_COMMANDS] is False
    flow, = _reauths(hass)

    entry.runtime_data = sv
    sv.get_user_info = AsyncMock(return_value=[{"customer": "AP-1"}])
    sv.get_otp_sms = AsyncMock(side_effect=[CommunicationError("sms down"), {}])
    sv.new_otp = lambda sms, pin: None
    sv.get_mqtt_access_token = AsyncMock(return_value={"access_token": "m9", "refresh_token": "mr9", "expires_in": 900})
    configure = hass.config_entries.flow.async_configure
    with patch("custom_components.stellantis_vehicles.async_setup_entry", AsyncMock(return_value=True)):
        result = await configure(flow["flow_id"], {})
        # A failure stays visible and can be tried again.
        assert result["step_id"] == "reauth_confirm" and "sms down" in result["errors"]["base"]
        result = await configure(flow["flow_id"], {})
        assert result["step_id"] == "otp"
        result = await configure(flow["flow_id"], {"sms_code": "123456", "pin_code": "1234"})
        assert result["step_id"] == "options"
        result = await configure(flow["flow_id"], {"notifications": True, "anonymize_logs": True})
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data[FIELD_REMOTE_COMMANDS] is True and entry.data["mqtt"]["access_token"] == "m9"
    assert entry.data["oauth"]["refresh_token"] == "r0"


async def test_dead_oauth_login_spends_no_otp_and_asks_for_the_login(hass, make):
    sv, entry, cloud = make()
    cloud.refresh_ok = False
    sv._oauth_rejected_refresh_token = "r0"
    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()
    assert cloud.grants == ["refresh_token"]
    flow, = _reauths(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "oauth_mode"


async def test_missing_otp_file_is_not_retried(hass, make):
    sv, entry, cloud = make()
    cloud.refresh_ok = False
    sv.otp, cloud.otp_error = None, ConfigEntryAuthFailed("OTP file not found")
    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()
    assert entry.data[FIELD_REMOTE_COMMANDS] is False and len(_reauths(hass)) == 1


@pytest.mark.parametrize("error", [None, RateLimitException("rate_limit"), ConfigException("Can't get otp code")])
async def test_renewal_without_an_otp_keeps_the_refresh_token(hass, make, error):
    sv, entry, cloud = make(refresh_token_days=-1)
    cloud.otp_ok, cloud.otp_error = False, error
    await sv.scheduled_mqtt_token_refresh()
    assert cloud.grants[-1] == "refresh_token" and entry.data["mqtt"]["access_token"] == "m1"
    assert entry.data[FIELD_REMOTE_COMMANDS] is True


async def test_config_flow_client_retries_a_401_once(hass):
    """ #728: the config flow client has no refresh_oauth_token_request. """
    class Resp:
        status = 401
        async def text(self): return "{}"
        async def json(self): return {}
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False

    class Session:
        closed = False
        calls = 0
        def request(self, *args, **kwargs):
            Session.calls += 1
            return Resp()
        async def close(self): pass

    oauth = StellantisOauth(hass)
    oauth.start_session = lambda: setattr(oauth, "_session", Session())
    with patch("custom_components.stellantis_vehicles.client.psa.client.asyncio.sleep", AsyncMock()):
        with pytest.raises(CommunicationError, match="401"):
            await oauth.make_http_request("https://api.example", "GET", {"Authorization": "Bearer x"})
        assert Session.calls == 2
        # The login service (credentials in the body) is not asked twice.
        with pytest.raises(CommunicationError, match="401"):
            await oauth.make_http_request("https://worker.example", "POST", None, None, {"email": "e"})
        assert Session.calls == 3
