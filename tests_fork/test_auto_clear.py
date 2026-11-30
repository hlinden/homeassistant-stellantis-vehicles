import sys, types, importlib, asyncio, logging
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import stub
sys.path.insert(0, str(ROOT / "custom_components"))
logging.basicConfig(level=logging.WARNING)
import homeassistant.const as hconst
hconst.ATTR_DEVICE_ID = "device_id"
pkg = types.ModuleType("stellantis_vehicles")
pkg.__path__ = [str(ROOT / "custom_components" / "stellantis_vehicles")]
sys.modules["stellantis_vehicles"] = pkg

base = importlib.import_module("stellantis_vehicles.base")
prec = importlib.import_module("stellantis_vehicles.client.psa.preconditioning")

# Thursday 26 Nov 2026, the group of the real run: ready at 06:44/06:59/07:14/07:29
tz = datetime.now().astimezone().tzinfo
NOW = [None]
base.get_datetime = prec.get_datetime = lambda: NOW[0]
def at(h, m, s=30):
    NOW[0] = datetime(2026, 11, 26, h, m, s, tzinfo=tz)

def slot(n, h, m, day="Thu"):
    return {"slot": n, "enabled": True, "start": f"PT{h}H{m}M", "occurence": {"day": [day]}}
GROUP = (slot(1, 6, 44), slot(2, 6, 59), slot(3, 7, 14), slot(4, 7, 29))

def data(status="Disabled", programs=GROUP, moving=False):
    return {"preconditionning": {"airConditioning": {"status": status, "programs": list(programs)}},
            "kinetic": {"moving": moving}, "ignition": {"type": "Stop"}}

class C(prec.PreconditioningCoordinator):
    def __init__(self, d, sensors):
        self.data = d; self._vehicle = {"vin":"VIN1","type":"Electric"}
        self._sensors = dict(sensors); self._dropped_programs = set(); self._commands_history = {}; self._programs_override = None; self._programs_override_at = None; self._programs_override_action_id = None; self._auto_clear_action_id = None; self._auto_clear_failures = 0; self._auto_clear_next_at = None; self._auto_clear_last_status = None; self._command_queue = []; self._wakeup = None; self._woken_at = None; self._unreachable_at = None; self._mqtt_state = {}; self.sent = []
        self._manage_charge_limit_sent = False; self._last_trip = None
        self._update_interval_seconds = 60
    async def send_command(self, n, s, m, retry=False, internal=False): self.sent.append((n, s, m))
    async def async_refresh(self): pass
    async def get_vehicle_last_trip(self): pass
    def get_translation(self, path, default=None):
        return "Clear preconditioning programs automatically" if "switch." in path else (default or "Clear preconditioning programs")
    @property
    def vehicle_type(self): return "Electric"

on = {"switch_clear_programs_automatically": True}
def run(c):
    # As during a real update: the fresh data is passed in, self.data still
    # holds the previous cycle (here: nothing yet).
    new_data, c.data = c.data, None
    asyncio.run(c.after_async_update_data(new_data)); return len(c.sent)

def all_cleared(c):
    sent = c.sent[0][2]["programs"]
    return all(sent[f"program{n}"]["hour"] == 34 and not sent[f"program{n}"]["on"] for n in range(1, 5))

# a run that ends while later slots of the group are still to come: nothing.
# In every measured run, the slot after such a clear did not start.
for h, m, label in ((6, 45, "slot 1"), (7, 0, "slot 2"), (7, 15, "slot 3")):
    at(h, m)
    c = C(data("Disabled"), {**on, "preconditioning": "Enabled"})
    assert run(c) == 0, f"no clear after {label}, the next slot is still to come"
    c = C(data("Disabled"), {**on, "preconditioning": "Disabled"})
    assert run(c) == 0, f"no clear after {label} either without a run"
print("after slot 1, 2, 3   -> no clear")

# a run ending between slots, with nothing new spent: nothing
at(6, 50)
c = C(data("Disabled"), {**on, "preconditioning": "Enabled"})
assert run(c) == 0
print("run ends mid-group   -> no command")

# after the last slot: all four in one command
at(7, 30)
c = C(data("Disabled"), {**on, "preconditioning": "Enabled"})
assert run(c) == 1, "expected a clear when the last run ended"
assert all_cleared(c)
print("after slot 4         -> cleared all four in one command")

# ... also without a run, once the last time has passed
at(9, 0)
c = C(data("Disabled"), {**on, "preconditioning": "Disabled"})
assert run(c) == 1 and all_cleared(c)
print("last slot long past  -> cleared all four")

# but not while a session is still running
at(7, 30)
c = C(data("Enabled"), {**on, "preconditioning": "Enabled"})
assert run(c) == 0
print("still running        -> no command")

# driving off clears everything, spent or not
at(7, 5)
c = C(data("Disabled", moving=True), {**on, "preconditioning": "Enabled", "moving": False})
assert run(c) == 1 and all_cleared(c)
c = C(data("Enabled", moving=True), {**on, "preconditioning": "Enabled", "moving": False})
assert run(c) == 1 and all_cleared(c), "even during a session: the departure has happened"
print("moving during slot 2 -> cleared all four")

# already moving, nothing spent -> nothing
at(6, 30)
c = C(data("Disabled", moving=True), {**on, "preconditioning": "Disabled", "moving": True})
assert run(c) == 0
print("already moving       -> no command")

# a slot for another weekday is not "still to come" today
at(7, 30)
leftover = GROUP[:3] + (slot(4, 17, 28, day="Wed"),)
c = C(data("Disabled", programs=leftover), {**on, "preconditioning": "Enabled"})
assert run(c) == 1 and all_cleared(c), "another weekday's slot must not hold back today's clear"
print("leftover for Wed     -> does not block, cleared with the group")

# ... and on its own it is not spent today either
c = C(data("Disabled", programs=(slot(4, 17, 28, day="Wed"),)), {**on, "preconditioning": "Disabled"})
assert run(c) == 0
print("only another weekday -> no command")

# a later, separate program today keeps the spent group waiting
c = C(data("Disabled", programs=GROUP[:3] + (slot(4, 18, 0),)), {**on, "preconditioning": "Enabled"})
assert run(c) == 0
print("later slot today     -> waits for it")

# a write the vehicle has not reported yet is not wiped by a clear built from it
at(7, 30)
c = C(data("Disabled"), {**on, "preconditioning": "Enabled"})
written = c.get_programs(c.data, use_override=False)
written["program1"] = {"day": [0, 0, 0, 1, 0, 0, 0], "hour": 18, "minute": 0, "on": 1}
c._set_programs_override(written, None)
assert run(c) == 0
print("unconfirmed write    -> left alone")

# nothing to clear -> no pointless command
c = C(data("Disabled", programs=(), moving=True), {**on, "preconditioning": "Disabled", "moving": False})
assert run(c) == 0
print("no programs set      -> no command")

# switch off -> nothing
c = C(data("Disabled", moving=True), {"switch_clear_programs_automatically": False, "preconditioning": "Enabled", "moving": False})
assert run(c) == 0
print("switch off           -> no command")

# the command history must show which path cleared
c = C(data("Disabled"), {**on, "preconditioning": "Enabled"})
run(c)
assert c.sent[0][0] == "Clear preconditioning programs automatically", c.sent[0][0]
print("labelled             ->", c.sent[0][0])

# another command still pending: the clear is refused, the update must not fail
class Busy(C):
    async def send_command(self, n, s, m, retry=False, internal=False):
        raise base.ServiceValidationError(translation_domain="stellantis_vehicles", translation_key="command_already_pending")
c = Busy(data("Disabled"), {**on, "preconditioning": "Disabled", "moving": False})
run(c)
print("command pending      -> update survives, retried next cycle")
print("ALL OK")
