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

async def main():
    # --- 30 November: the script runs while the WakeUp is pending ----------
    c = C(); st = c._stellantis
    await wakeup(c)
    await status(c, "a1", "900")
    advance(95)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert len(st.sent) == 1, "the write waits for the WakeUp"
    assert (WRITE, "queued") in history(c)
    advance(10)
    await status(c, "a1", "903")
    assert len(st.sent) == 1
    await status(c, "a1", "0")
    assert len(st.sent) == 2, "Complete of the WakeUp sends the write at once"
    assert st.sent[1]["asap"] == "deactivate" and st.sent[1]["programs"]["program4"]["hour"] == 9
    assert c._command_queue == [] and c.programs_unconfirmed
    await run_later(st)
    assert len(st.sent) == 2, "the queue timer finds nothing left"
    print("write during WakeUp  -> sent right after its Complete")

    # a WakeUp that times out still lets the write go out (it brings its own wake attempt and resend)
    c = C(); st = c._stellantis
    await wakeup(c)
    await status(c, "a1", "900")
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "300")
    assert len(st.sent) == 2, "sent after the WakeUp's Timeout too"
    close_later(st)
    print("WakeUp times out     -> write sent anyway")

    # an invalid write still fails at once, queued or not
    c = C(); st = c._stellantis
    await wakeup(c)
    try:
        await c.send_preconditioning_programs(WRITE, [(1, [0] * 7, 8, 18, True)])
        raise AssertionError("must be refused")
    except base.ServiceValidationError as e:
        assert e.translation_key == "preconditioning_program_days_missing"
    assert c._command_queue == []
    close_later(st)
    print("invalid write        -> refused at once")

    # the queue keeps its order: clear, then start
    c = C(); st = c._stellantis
    car_reports(c, SLOTS)
    await wakeup(c)
    assert await c.send_preconditioning_programs_clear(CLEAR) is None
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "0")
    assert len(st.sent) == 2 and st.sent[1]["programs"]["program1"]["on"] == 0, "the clear first"
    await status(c, "a2", "0")
    assert len(st.sent) == 3 and st.sent[2]["asap"] == "activate", "then the start"
    close_later(st)
    print("clear, start queued  -> sent in order")

    # the clear button replaces queued writes
    c = C(); st = c._stellantis
    car_reports(c, SLOTS)
    await wakeup(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await c.send_preconditioning_programs_clear(CLEAR)
    assert [q["kind"] for q in c._command_queue] == ["clear"]
    assert (WRITE, "queue_dropped") in history(c)
    close_later(st)
    print("clear while queued   -> replaces the write")

    # the automatic clear leaves the vehicle alone while something is queued
    c = C(); st = c._stellantis
    c._sensors["switch_clear_programs_automatically"] = True
    c._command_queue = [{"kind": "start", "name": START, "queued_at": base.get_datetime()}]
    await c._auto_clear_preconditioning_programs(c.data)
    assert st.sent == []
    print("automatic clear      -> waits for the queue")

    # --- 30 November 08:03: Timeout, resend Forwarded, car reports, Timeout --
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "900")
    advance(141)
    await status(c, "a1", "300")
    assert len(st.later) == 1, "the car does not report the programs yet: resent"
    await run_later(st)
    await status(c, "a2", "900")
    await status(c, "a2", "903")
    advance(60)
    car_reports(c, SLOTS)
    advance(72)
    await status(c, "a2", "300")
    assert st.notified == [], "the car reports the programs: no notification"
    assert statuses(c, "a2")[-2:] == ["300", "landed"], statuses(c, "a2")
    assert c._command_outcome("a1") == "complete"
    assert "stellantis_vehicles_vin1_preconditioning_program_1_3" in st.dismissed
    assert st.later == [], "and no second resend"
    advance(400)
    c._check_unconfirmed_commands(); await asyncio.sleep(0)
    assert st.notified == []
    print("Timeout after report -> landed, no notification")

    # --- the report comes after the failure --------------------------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "900")
    advance(301)
    c._check_unconfirmed_commands(); await asyncio.sleep(0)
    assert [k for k, *_ in st.notified] == ["program_unconfirmed"]
    advance(120)
    new_data = {"preconditionning": {"airConditioning": {"status": "Disabled", "programs": []}}}
    car_reports(types.SimpleNamespace(data=new_data), SLOTS)
    c._check_landed_commands(new_data)
    assert statuses(c, "a1")[-2:] == ["unconfirmed", "landed"]
    assert st.dismissed == ["stellantis_vehicles_vin1_preconditioning_program_1_3"]
    c._check_landed_commands(new_data)
    assert statuses(c, "a1").count("landed") == 1, "booked once"
    print("report after failure -> landed, notification dismissed")

    # --- a different report is a real failure -------------------------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs(WRITE, SLOTS)
    car_reports(c, SLOTS[:3] + [(4, MON, 9, 4, True)])
    await status(c, "a1", "500")
    assert [k for k, *_ in st.notified] == ["command_error"]
    c2 = C(); st2 = c2._stellantis
    await c2.send_preconditioning_programs(WRITE, SLOTS[:1])
    car_reports(c2, [(1, MON, 8, 18, False)])
    await status(c2, "a1", "500")
    assert [k for k, *_ in st2.notified] == ["command_error"], "a slot written on must be on"
    print("other programs       -> still a failure")

    # without any program data nothing counts as landed
    c = C(); st = c._stellantis
    c.data = {}
    await c.send_preconditioning_programs_clear(CLEAR)
    await status(c, "a1", "500")
    assert [k for k, *_ in st.notified] == ["command_error"]
    print("no program data      -> still a failure")

    # a start is not a program write
    c = C(); st = c._stellantis
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "502")
    assert [k for k, *_ in st.notified] == ["command_error"]
    print("start                -> not covered")

    # --- a sleeping car is woken first --------------------------------------
    def asleep(c, minutes=15 * 60):
        c.data["updatedAt"] = (base.get_datetime() - timedelta(minutes=minutes)).isoformat()
    def kinds(st):
        return ["wakeup" if m.get("action") == "state" else m["asap"] for m in st.sent]

    # this morning: the first WakeUp times out, the second wakes it
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert kinds(st) == ["wakeup"], kinds(st)
    assert (WRITE, "queued") in history(c)
    advance(139)
    await status(c, "a1", "300")
    assert kinds(st) == ["wakeup", "wakeup"], "a second WakeUp right away"
    await status(c, "a2", "903")
    await status(c, "a2", "0")
    assert kinds(st) == ["wakeup", "wakeup", "deactivate"], "the write right after the Complete"
    assert st.notified == [], "a WakeUp that failed on the way is not reported"
    # a second command within minutes needs no new WakeUp
    await status(c, "a3", "0")
    await c.send_preconditioning_command(START, "activate")
    assert kinds(st)[-1] == "activate"
    close_later(st)
    print("asleep, WakeUp fails -> second WakeUp, then the write")

    # the first WakeUp answers
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "0")
    assert kinds(st) == ["wakeup", "activate"]
    close_later(st)
    print("asleep, WakeUp works -> start right after it")

    # three failures: nothing sent, one notification
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    for a in ("a1", "a2", "a3"):
        await status(c, a, "300")
    await asyncio.sleep(0)
    assert kinds(st) == ["wakeup"] * 3 and len(c._command_queue) == 1, "kept a while for late data"
    assert st.notified == []
    advance(599); await run_later(st)
    assert kinds(st) == ["wakeup"] * 3 and len(c._command_queue) == 1
    advance(2); await run_later(st)
    assert kinds(st) == ["wakeup"] * 3 and c._command_queue == []
    assert [k for k, *_ in st.notified] == ["vehicle_unreachable"], st.notified
    assert st.notified[0][1] == "stellantis_vehicles_vin1_vehicle_unreachable"
    assert (WRITE, "queue_dropped") in history(c)
    await run_later(st)
    assert len(st.sent) == 3
    close_later(st)
    print("three WakeUps fail   -> 10 minutes more, then nothing sent, one notification")

    # a WakeUp that goes quiet counts as failed once the wait is over
    c = C(); st = c._stellantis; asleep(c)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    await status(c, "a1", "900")
    for _ in range(9):
        advance(30); await run_later(st)
    assert kinds(st) == ["wakeup"], "still waiting for the first"
    advance(31); await run_later(st)
    assert kinds(st) == ["wakeup", "wakeup"], kinds(st)
    close_later(st)
    print("WakeUp goes quiet    -> next WakeUp after 5 minutes")

    # fresh data: no WakeUp
    c = C(); st = c._stellantis; asleep(c, minutes=2)
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert kinds(st) == ["deactivate"]
    close_later(st)
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert kinds(st) == ["deactivate"], "unknown data age: no WakeUp"
    close_later(st)
    print("fresh or unknown     -> no WakeUp")

    # recent MQTT event counts as fresh data
    c = C(); st = c._stellantis; asleep(c)
    c._mqtt_state = {"timestamp": (base.get_datetime() - timedelta(minutes=1)).isoformat()}
    await c.send_preconditioning_command(START, "activate")
    assert kinds(st) == ["activate"]
    close_later(st)
    print("fresh MQTT event     -> no WakeUp")

    # rate limited: the command goes without
    c = C(); st = c._stellantis; asleep(c)
    async def limited(name, internal=False):
        raise prec.RateLimitException("rate_limit")
    c.send_wakeup_command = limited
    await c.send_preconditioning_programs(WRITE, SLOTS)
    assert kinds(st) == ["deactivate"]
    close_later(st)
    print("WakeUp rate limited  -> command sent without")

    # the automatic clear does not wake the car and waits for a wake sequence
    c = C(); st = c._stellantis; asleep(c)
    car_reports(c, SLOTS)
    await c.send_preconditioning_programs_clear("Clear automatically", internal=True)
    assert kinds(st) == ["deactivate"]
    close_later(st)
    print("automatic clear      -> no WakeUp")
    print("ALL OK")

asyncio.run(main())
