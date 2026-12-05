import sys, types, importlib, asyncio, logging
from copy import deepcopy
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
NOW = [datetime(2026, 12, 5, 16, 42, 55, tzinfo=tz)]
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

WRITE = "Preconditioning program 1 (+3)"
CLEAR = "Clear preconditioning programs"
START = "Preconditioning start"
MON = [1, 0, 0, 0, 0, 0, 0]
SLOTS = [(1, MON, 8, 18, True), (2, MON, 8, 33, True), (3, MON, 8, 48, True), (4, MON, 9, 3, True)]

async def status(c, action_id, code):
    await c.update_command_history(action_id, code, code)
    await asyncio.sleep(0)

def history(c):
    return [(cmd["name"], u["info"]) for cmd in c._commands_history.values() for u in cmd["updates"]]

def statuses(c, action_id):
    return [u["info"] for u in c._commands_history[action_id]["updates"]]

def car_reports(c, slots):
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    c.data["preconditionning"]["airConditioning"]["programs"] = [
        {"slot": s, "enabled": on, "start": f"PT{h}H{m}M", "occurence": {"day": [days[i] for i, d in enumerate(day) if d]}}
        for s, day, h, m, on in slots]

async def wakeup(c):
    return await c.send_command("WakeUp", "/VehCharge/state", {"action": "state"})

async def run_later(st):
    later, st.later = st.later, []
    for coro in later:
        await coro
    await asyncio.sleep(0)

def close_later(st):
    for coro in st.later:
        coro.close()
    st.later = []

def asleep(c, minutes=15 * 60):
    c.data["updatedAt"] = (base.get_datetime() - timedelta(minutes=minutes)).isoformat()

def car_sends(c, seconds_after_wakeup, wakeup_id="a1", data=None):
    """ Vehicle data stamped this many seconds after the WakeUp was sent. """
    stamp = c._commands_history[wakeup_id]["sent_at"] + timedelta(seconds=seconds_after_wakeup)
    (c.data if data is None else data)["updatedAt"] = stamp.isoformat()

def kinds(st):
    return ["wakeup" if m.get("action") == "state" else m["asap"] for m in st.sent]

async def main():
    # --- 5 December 16:42: the WakeUp button, the car answers, Timeout ------
    c = C(); st = c._stellantis; asleep(c, minutes=21 * 60)
    await wakeup(c)
    await status(c, "a1", "900")
    advance(9); await status(c, "a1", "903")
    advance(66); car_sends(c, 66)
    advance(70); await status(c, "a1", "300")
    assert statuses(c, "a1") == ["900", "903", "300", "woken"], statuses(c, "a1")
    assert st.notified == [], "no failure for a WakeUp the car answered"
    assert c.activity[0] == "idle", c.activity
    assert c.activity[1]["steps"][0]["status"] == "woken"
    print("WakeUp, data, Timeout -> woken, no notification, activity not failed")

    # the data only arrives after the Timeout
    c = C(); st = c._stellantis; asleep(c, minutes=21 * 60)
    await wakeup(c)
    advance(136); await status(c, "a1", "300")
    assert [k for k, *_ in st.notified] == ["command_error"]
    assert c.activity[0] == "failed"
    advance(120)
    new_data = deepcopy(c.data); car_sends(c, 66, data=new_data)
    assert c._check_landed_commands(new_data)
    assert statuses(c, "a1")[-2:] == ["300", "woken"]
    assert st.dismissed == ["stellantis_vehicles_vin1_wakeup"], st.dismissed
    c.data = new_data
    assert c.activity[0] == "idle"
    assert not c._check_landed_commands(new_data), "booked once"
    print("data after Timeout    -> woken, notification dismissed")

    # data stamped before the WakeUp proves nothing
    c = C(); st = c._stellantis; asleep(c, minutes=21 * 60)
    await wakeup(c)
    car_sends(c, -5)
    await status(c, "a1", "300")
    assert statuses(c, "a1") == ["300"] and [k for k, *_ in st.notified] == ["command_error"]
    print("older data            -> still a failure")

    # --- the wake loop before a write: the first WakeUp's data counts -------
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "900")
    advance(66); car_sends(c, 7)
    advance(70); await status(c, "a1", "300")
    assert kinds(st) == ["wakeup", "deactivate"], kinds(st)
    assert statuses(c, "a1")[-1] == "woken"
    assert c._wakeup is None and c._unreachable_at is None
    close_later(st)
    print("internal WakeUp woken -> the write right after, no second WakeUp")

    # --- 3 December 20:01: three Timeouts, the data comes 11 minutes late ---
    c = C(); st = c._stellantis; asleep(c, minutes=10 * 60)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    for a_id in ("a1", "a2", "a3"):
        advance(150); await status(c, a_id, "300")
    assert kinds(st) == ["wakeup"] * 3
    assert c.activity[0] == "waiting" and st.notified == []
    # HA's script tries again meanwhile: queued, no new WakeUps
    advance(110)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert kinds(st) == ["wakeup"] * 3 and len(c._command_queue) == 2
    await run_later(st)
    assert kinds(st) == ["wakeup"] * 3
    # 20:12:48: the cloud serves data the car stamped at 20:01:10
    advance(140)
    new_data = deepcopy(c.data); car_sends(c, 7, data=new_data)
    c._check_landed_commands(new_data)
    await c._send_queued_commands(new_data)
    assert kinds(st) == ["wakeup"] * 3 + ["deactivate"], kinds(st)
    assert [statuses(c, a)[-1] for a in ("a1", "a2", "a3")] == ["woken", "300", "300"]
    assert st.notified == [] and c._unreachable_at is None
    assert len(c._command_queue) == 1, "the second write waits for the first"
    await status(c, "a4", "0")
    assert kinds(st)[-1] == "deactivate" and len(st.sent) == 5 and c._command_queue == [], "and needs no new WakeUp"
    close_later(st)
    print("data 11 minutes late  -> the write goes out then, no notification")

    # the user's WakeUp button during the wait
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_command(START, "activate")
    for a_id in ("a1", "a2", "a3"):
        advance(150); await status(c, a_id, "300")
    advance(60)
    await wakeup(c)
    await status(c, "a4", "0")
    assert kinds(st) == ["wakeup"] * 4 + ["activate"], kinds(st)
    close_later(st)
    print("WakeUp button waiting -> the start right after its Complete")

    # the queue is not given up by the 20 minute rule while the wakeups decide
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "900")
    for a_id in ("a2", "a3"):
        for _ in range(11):
            advance(30); await run_later(st)
        await status(c, a_id, "900")
    for _ in range(11):
        advance(30); await run_later(st)
    assert kinds(st) == ["wakeup"] * 3 and len(c._command_queue) == 1, (kinds(st), c._command_queue)
    assert st.notified == []
    for _ in range(20):
        advance(30); await run_later(st)
    assert [k for k, *_ in st.notified] == ["vehicle_unreachable"], st.notified
    close_later(st)
    print("quiet WakeUps         -> unreachable after the wait, not queue_dropped")

    # an MQTT event from the car counts too
    c = C(); st = c._stellantis; asleep(c, minutes=21 * 60)
    c._mqtt_last_key = None; c._mqtt_changed_at = {}
    await wakeup(c)
    advance(136); await status(c, "a1", "300")
    stamp = c._commands_history["a1"]["sent_at"] + timedelta(seconds=60)
    c.apply_mqtt_event({"timestamp": stamp.isoformat(), "event_counter": 1, "doors": {"locking_state_code": 3}})
    assert statuses(c, "a1")[-1] == "woken"
    print("MQTT event after it   -> woken")
    print("ALL OK")

asyncio.run(main())
