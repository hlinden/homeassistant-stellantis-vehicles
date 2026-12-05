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
NOW = [datetime(2026, 11, 30, 7, 53, 44, tzinfo=tz)]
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

def act(c):
    return c.activity[0]

async def main():
    c = C(); st = c._stellantis
    assert act(c) == "idle" and c.activity[1]["steps"] == []
    print("nothing              -> idle")

    # this morning, step by step
    asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    state, a = c.activity
    assert state == "waking" and a["attempt"] == 1 and a["attempts_max"] == 3 and a["waiting"] == [WRITE], (state, a)
    await status(c, "a1", "900")
    advance(139)
    await status(c, "a1", "300")
    state, a = c.activity
    assert state == "waking" and a["attempt"] == 2, (state, a)
    await status(c, "a2", "0")
    state, a = c.activity
    assert state == "sending" and a["command"] == WRITE and "waiting" not in a, (state, a)
    assert [(s["command"], s["status"]) for s in a["steps"]][:3] == [("WakeUp", "0"), ("WakeUp", "300"), ("WakeUp", "900")], a["steps"]
    await status(c, "a3", "900")
    assert c.activity[1]["status"] == "900"
    await status(c, "a3", "0")
    car_reports(c, SLOTS)
    state, a = c.activity
    assert state == "programmed" and a["next_program"].startswith("2026-11-30T08:18"), (state, a)
    c.data["preconditionning"]["airConditioning"]["status"] = "Enabled"
    assert act(c) == "preconditioning"
    c.data["preconditionning"]["airConditioning"]["status"] = "Disabled"
    steps = c.activity[1]["steps"]
    assert steps[0]["command"] == WRITE and steps[0]["status"] == "0"
    assert all(set(s) == {"time", "command", "status", "label"} for s in steps)
    close_later(st)
    print("wake, send, set, run -> waking 1, waking 2, sending, programmed, preconditioning")

    # three failed WakeUps
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_command(START, "activate")
    for a_id in ("a1", "a2", "a3"):
        await status(c, a_id, "300")
    assert act(c) == "waiting", "waiting for late data first"
    advance(601); await run_later(st)
    assert act(c) == "unreachable"
    advance(1801)
    assert act(c) == "idle"
    close_later(st)
    print("not reachable        -> waiting 10 minutes, then unreachable for 30")

    # a failed command
    c = C(); st = c._stellantis
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "502")
    state, a = c.activity
    assert state == "failed" and a["command"] == START and a["status"] == "502", (state, a)
    advance(1801)
    assert act(c) == "idle"
    print("failed               -> failed for 30 minutes")

    # a write that landed is not a failure
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs(WRITE, SLOTS)
    car_reports(c, SLOTS)
    await status(c, "a1", "500")
    assert act(c) == "programmed"
    print("landed               -> programmed")

    # waiting behind a manual WakeUp
    c = C(); st = c._stellantis
    await wakeup(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    state, a = c.activity
    assert state == "waking" and a["attempt"] == 1 and a["attempts_max"] == 1 and a["waiting"] == [WRITE]
    close_later(st)
    print("manual WakeUp        -> waking, write waiting")
    close_later(st)
    print("ALL OK")

asyncio.run(main())
