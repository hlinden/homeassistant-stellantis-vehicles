import sys, types, importlib, asyncio, logging
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import stub
sys.path.insert(0, str(ROOT / "custom_components"))
logging.basicConfig(level=logging.CRITICAL)
import homeassistant.const as hconst
hconst.ATTR_DEVICE_ID = "device_id"
pkg = types.ModuleType("stellantis_vehicles")
pkg.__path__ = [str(ROOT / "custom_components" / "stellantis_vehicles")]
sys.modules["stellantis_vehicles"] = pkg

base = importlib.import_module("stellantis_vehicles.base")
prec = importlib.import_module("stellantis_vehicles.client.psa.preconditioning")

tz = datetime.now().astimezone().tzinfo
NOW = [datetime(2026, 11, 26, 17, 13, 0, tzinfo=tz)]
base.get_datetime = prec.get_datetime = lambda: NOW[0]
def advance(seconds):
    NOW[0] = NOW[0] + timedelta(seconds=seconds)

class FakeStellantis:
    def __init__(self):
        self.action = 0
        self.sent = []
        self.notified = []
        self.dismissed = []
        self.later = []
    async def send_mqtt_message(self, service, message, vehicle):
        self.action += 1
        self.sent.append(message)
        return f"a{self.action}"
    async def hass_notify(self, key, notification_id=None, details=None):
        self.notified.append((key, notification_id, details))
    def hass_dismiss_notification(self, notification_id):
        self.dismissed.append(notification_id)
    def do_async(self, coro, delay=0, wait=True):
        if delay:
            self.later.append(coro)
        else:
            asyncio.ensure_future(coro)

class C(prec.PreconditioningCoordinator):
    def __init__(self):
        self.data = {"preconditionning": {"airConditioning": {"status": "Disabled", "programs": []}}}
        self._vehicle = {"vin": "VIN1", "type": "Electric"}
        self._sensors = {}
        self._dropped_programs = set()
        self._commands_history = {}
        self._pending_action_id = None
        self._command_queue = []; self._wakeup = None; self._woken_at = None; self._unreachable_at = None; self._mqtt_state = {}
        self._disabled_commands = []
        self._programs_override = None; self._programs_override_at = None; self._programs_override_action_id = None
        self._auto_clear_action_id = None; self._auto_clear_failures = 0; self._auto_clear_next_at = None; self._auto_clear_last_status = None
        self._translations = {}
        self._hass = None
        self._stellantis = FakeStellantis()
    def async_update_listeners(self): pass
    def _vehicle_display_name(self): return "Blauwal"

THU = [0, 0, 0, 1, 0, 0, 0]

async def write(c, name="Program 1"):
    await c.send_preconditioning_programs(name, [(1, THU, 17, 28, True)])

async def status(c, action_id, code):
    await c.update_command_history(action_id, code, code)
    await asyncio.sleep(0)

async def check(c):
    """ The check every coordinator update runs, and the notification it schedules. """
    c._check_unconfirmed_commands()
    await asyncio.sleep(0)

def statuses(c, action_id):
    return [u["info"] for u in c._commands_history[action_id]["updates"]]

async def main():
    # --- the Thursday write: Accepted, then silence, Timeout 19 h later ----
    c = C(); st = c._stellantis
    await write(c)
    await status(c, "a1", "900")
    advance(250)
    await check(c)
    assert st.notified == [], "still within the TTL"
    advance(60)
    await check(c)
    assert [k for k, *_ in st.notified] == ["program_unconfirmed"], st.notified
    key, nid, details = st.notified[0]
    assert nid == "stellantis_vehicles_vin1_program_1" and details == "Blauwal: Program 1: unconfirmed", st.notified[0]
    assert statuses(c, "a1")[-1] == "unconfirmed", "the command status shows it"
    assert c.get_programs()["program1"]["hour"] == 34, "the entities show what the vehicle holds"
    await check(c)
    assert len(st.notified) == 1, "reported once"
    print("silent write         -> one notification after the TTL")

    advance(19 * 3600)
    await status(c, "a1", "300")
    assert st.later == [] and len(st.sent) == 1, "a timeout 19 h late must not resend the old payload"
    assert len(st.notified) == 1, "and not notify a second time"
    print("Timeout 19 h late    -> no resend, no second notification")

    # --- a late Complete clears the notification it caused ----------------
    c = C(); st = c._stellantis
    await write(c)
    advance(301)
    await check(c)
    await status(c, "a1", "0")
    assert st.dismissed == ["stellantis_vehicles_vin1_program_1"]
    print("late Complete        -> dismissed")

    # --- a timeout within a few minutes is still resent --------------------
    c = C(); st = c._stellantis
    await write(c)
    advance(240)
    await status(c, "a1", "300")
    assert len(st.later) == 1, "a timeout 4 minutes after sending is resent"
    print("Timeout after 4 min  -> resent")

    # ... and a silent resend is reported once, as the original command
    await st.later.pop()
    assert c._commands_history["a1"]["resent_as"] == "a2"
    advance(200)
    await check(c)
    assert st.notified == [], "the resend is still within its TTL"
    advance(120)
    await check(c)
    assert [k for k, *_ in st.notified] == ["program_unconfirmed"], st.notified
    assert statuses(c, "a2")[-1] == "unconfirmed"
    advance(3600)
    await status(c, "a2", "300")
    assert len(st.notified) == 1, "the resend's late timeout is not reported again"
    print("silent resend        -> one notification")

    # --- a command with a final status is reported by that, not twice ----
    c = C(); st = c._stellantis
    await write(c)
    await status(c, "a1", "500")
    advance(400)
    await check(c)
    assert [k for k, *_ in st.notified] == ["command_error"], st.notified
    print("final failure        -> its own notification only")

    c = C(); st = c._stellantis
    await write(c)
    await status(c, "a1", "903")
    await status(c, "a1", "0")
    advance(400)
    await check(c)
    assert st.notified == []
    print("Complete             -> nothing")

    # --- the clear button is watched, the automatic clear is not ----------
    c = C(); st = c._stellantis
    c.data["preconditionning"]["airConditioning"]["programs"] = [
        {"slot": 1, "enabled": True, "start": "PT17H28M", "occurence": {"day": ["Thu"]}}]
    await c.send_preconditioning_programs_clear("Clear preconditioning programs")
    advance(301)
    await check(c)
    assert [k for k, *_ in st.notified] == ["program_unconfirmed"]
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs_clear("Clear automatically", internal=True)
    advance(301)
    await check(c)
    assert st.notified == [], "the automatic clear reports through its own backoff"
    print("clear button watched, automatic clear not")
    print("ALL OK")

asyncio.run(main())
