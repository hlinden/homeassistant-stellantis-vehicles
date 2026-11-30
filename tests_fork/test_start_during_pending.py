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

CLEAR = "Clear preconditioning programs"
START = "Preconditioning start"
THU = [0, 0, 0, 1, 0, 0, 0]

async def status(c, action_id, code):
    await c.update_command_history(action_id, code, code)
    await asyncio.sleep(0)

def history(c):
    return [(cmd["name"], u["info"]) for cmd in c._commands_history.values() for u in cmd["updates"]]

def set_program(c):
    c.data["preconditionning"]["airConditioning"]["programs"] = [
        {"slot": 1, "enabled": True, "start": "PT17H28M", "occurence": {"day": ["Thu"]}}]

async def run_later(st):
    """ Run the delayed coroutines scheduled so far, as their delay passes. """
    later, st.later = st.later, []
    for coro in later:
        await coro
    await asyncio.sleep(0)

async def main():
    # --- the sequence of 27 November: clear, start 22 s later -------------
    c = C(); st = c._stellantis; set_program(c)
    await c.send_preconditioning_programs_clear(CLEAR)
    await status(c, "a1", "900")
    advance(21)
    await c.send_preconditioning_command(START, "activate")
    assert len(st.sent) == 1, "the start waits for the clear"
    assert (START, "queued") in history(c), history(c)
    advance(79)
    assert c.pending_action, "100 s after Accepted the clear is still pending"
    await c.send_preconditioning_command(START, "activate")
    assert len(st.sent) == 1, "a second press is not sent either"
    advance(20)
    await status(c, "a1", "903")
    assert len(st.sent) == 1
    advance(4)
    await status(c, "a1", "0")
    assert len(st.sent) == 2, "Complete sends the waiting start"
    start = st.sent[1]
    assert start["asap"] == "activate"
    assert start["programs"]["program1"]["hour"] == 34, "the start carries the cleared programs, not the old ones"
    assert c._command_queue == []
    assert c.pending_action and c._commands_history[c._pending_action_id]["name"] == START
    await run_later(st)
    assert len(st.sent) == 2, "the timer finds nothing left to send"
    print("clear, then start    -> start sent after Complete, with the cleared programs")

    # --- the pending guard ------------------------------------------------
    c = C(); st = c._stellantis
    await c.send_command("Horn", "/Horn", {})
    advance(59); assert c.pending_action
    advance(2); assert not c.pending_action, "nothing heard for 60 s"
    c = C(); st = c._stellantis
    await c.send_command("Horn", "/Horn", {})
    await status(c, "a1", "900")
    advance(299); assert c.pending_action
    advance(2); assert not c.pending_action, "Accepted and then 5 minutes of silence"
    c = C(); st = c._stellantis
    await c.send_command("Horn", "/Horn", {})
    await status(c, "a1", "500")
    assert not c.pending_action
    print("guard                -> 60 s unheard, 300 s after Accepted, off at a final status")

    # --- a final "Not confirmed" does not make the write pending again ----
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs("Program 1", [(1, THU, 17, 28, True)])
    await status(c, "a1", "900")
    advance(301)
    c._check_unconfirmed_commands(); await asyncio.sleep(0)
    assert history(c)[-1] == ("Program 1", "unconfirmed")
    assert not c.pending_action, "a final status ends the wait"
    print("Not confirmed        -> not pending")

    # --- a refused command shows in the command status ---------------------
    c = C(); st = c._stellantis
    await c.send_command("Horn", "/Horn", {})
    try:
        await c.send_command("Lights", "/Lights", {})
        raise AssertionError("must be refused")
    except base.ServiceValidationError:
        pass
    assert ("Lights", "refused_pending") in history(c)
    assert c.command_history[next(iter(c.command_history))] == "Lights: refused_pending", c.command_history
    try:
        await c.send_command("Clear automatically", "/ThermalPrecond", {}, internal=True)
    except base.ServiceValidationError:
        pass
    assert ("Clear automatically", "refused_pending") not in history(c), "the automatic clear retries silently"
    print("refused              -> command status entry")

    # --- 502 is notified --------------------------------------------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "502")
    await asyncio.sleep(0)
    assert [k for k, *_ in st.notified] == ["command_error"], st.notified
    assert st.notified[0][1] == "stellantis_vehicles_vin1_preconditioning_start"
    print("Duplicate            -> notified")

    # --- the stop cancels a waiting start ---------------------------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs_clear(CLEAR)
    await c.send_preconditioning_command(START, "activate")
    await c.send_preconditioning_command("Preconditioning stop", "deactivate")
    assert c._command_queue == [] and len(st.sent) == 1, "nothing runs, so no stop is sent either"
    assert (START, "queue_dropped") in history(c)
    await status(c, "a1", "0")
    assert len(st.sent) == 1, "the cancelled start stays cancelled"
    await run_later(st)
    assert len(st.sent) == 1, "and its timer finds nothing to send"
    print("stop while waiting   -> start cancelled")

    # --- a clear that times out is resent first ---------------------------
    c = C(); st = c._stellantis
    set_program(c)
    await c.send_preconditioning_programs_clear(CLEAR)
    await c.send_preconditioning_command(START, "activate")
    await status(c, "a1", "300")
    assert not c.pending_action and len(st.sent) == 1, "the resend of the clear comes first"
    resend = [x for x in st.later if x.cr_code.co_name == "_resend_command"]
    for x in st.later:
        if x not in resend: x.close()
    st.later = []
    await resend[0]
    assert len(st.sent) == 2 and st.sent[1]["asap"] == "deactivate"
    await status(c, "a2", "0")
    assert len(st.sent) == 3 and st.sent[2]["asap"] == "activate"
    print("clear times out      -> clear resent, then the start")

    # --- the timer sends it when the clear just goes quiet -----------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs_clear(CLEAR)
    await status(c, "a1", "900")
    await c.send_preconditioning_command(START, "activate")
    advance(30); await run_later(st)
    assert len(st.sent) == 1
    for _ in range(10):
        advance(30); await run_later(st)
    assert len(st.sent) == 2 and st.sent[1]["asap"] == "activate", "sent once the clear stopped blocking"
    assert st.later == []
    print("clear goes quiet     -> start sent after the guard")

    # --- a start that waits too long is dropped and notified ---------------
    c = C(); st = c._stellantis
    await c.send_preconditioning_programs_clear(CLEAR)
    await status(c, "a1", "900")
    await c.send_preconditioning_command(START, "activate")
    for _ in range(41):
        advance(30)
        await status(c, "a1", "903")
        await run_later(st)
    assert len(st.sent) == 1 and c._command_queue == []
    assert (START, "queue_dropped") in history(c)
    assert [k for k, *_ in st.notified] == ["command_error"], st.notified
    print("waits too long       -> dropped and notified")

    # --- the start and stop are sent as before when nothing is pending ----
    c = C(); st = c._stellantis
    await c.send_preconditioning_command(START, "activate")
    assert len(st.sent) == 1 and st.sent[0]["asap"] == "activate"
    print("nothing pending      -> sent at once")
    print("ALL OK")

asyncio.run(main())
