"""This fork's preconditioning work on top of the PSA vehicle coordinator.

Writable preconditioning programs, their automatic clear, the command queue,
the wakeups ahead of it, the resend of a timed out write, the checks of what
the vehicle reports, the notifications and the activity sensor. Kept apart
from upstream's files so that a merge from upstream touches as little of it as
possible: upstream's coordinators stay as they are, and the PSA client builds
this one instead (see client/psa/client.py). See FORK.md.
"""
import logging
import re
from copy import deepcopy
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

from ...utils import ( time_from_pt_string, get_datetime, parse_timestamp, rate_limit, SENSITIVE_DATA_FILTER, preconditioning_program_time )
from ...exceptions import CommunicationError, RateLimitException
from .coordinator import PsaVehicleCoordinator

from ...const import (
    DOMAIN,
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID,
    COMMAND_STATUS_STILL_IN_PROGRESS,
    PENDING_ACTION_UNHEARD_TIMEOUT,
    PRECONDITIONING_SERVICE,
    PRECONDITIONING_PROGRAM_ASAP,
    PRECONDITIONING_PROGRAM_SLOTS,
    PRECONDITIONING_PROGRAM_DISABLED_HOUR,
    PRECONDITIONING_PROGRAM_DISABLED_MINUTE,
    PRECONDITIONING_PROGRAMS_OVERRIDE_TTL,
    PRECONDITIONING_AUTO_CLEAR_BACKOFF,
    PRECONDITIONING_AUTO_CLEAR_NOTIFY_AFTER,
    COMMAND_RETRY_DELAY,
    COMMAND_RETRY_MAX_AGE,
    COMMAND_STATUS_UNCONFIRMED,
    COMMAND_STATUS_SUCCESS,
    COMMAND_STATUS_NOTIFY,
    PENDING_ACTION_IN_PROGRESS_TIMEOUT,
    PRECONDITIONING_QUEUE_MAX_WAIT,
    PRECONDITIONING_QUEUE_CHECK,
    COMMAND_STATUS_REFUSED_PENDING,
    COMMAND_STATUS_QUEUED,
    COMMAND_STATUS_QUEUE_DROPPED,
    COMMAND_STATUS_LANDED,
    COMMAND_LANDED_WINDOW,
    PRECONDITIONING_WAKEUP_DATA_AGE,
    PRECONDITIONING_WAKEUP_ATTEMPTS,
    PRECONDITIONING_WAKEUP_GRACE,
    COMMAND_STATUS_WOKEN,
    WAKEUP_SERVICE,
    ACTIVITY_RESULT_KEEP,
    ACTIVITY_STEPS_WINDOW,
    ACTIVITY_STEPS_MAX
)

_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)


class PreconditioningCoordinator(PsaVehicleCoordinator):
    def __init__(self, hass:HomeAssistant, config, vehicle, stellantis, translations, config_entry) -> None:
        super().__init__(hass, config, vehicle, stellantis, translations, config_entry)
        self._dropped_programs = set()
        self._programs_override = None
        self._programs_override_at = None
        # The command that wrote the override, see _programs_override_is_current
        self._programs_override_action_id = None
        # Automatic clear: the attempt in flight, failed attempts in a row and
        # when the next one may be made (see _auto_clear_preconditioning_programs)
        self._auto_clear_action_id = None
        self._auto_clear_failures = 0
        self._auto_clear_next_at = None
        self._auto_clear_last_status = None
        # Preconditioning commands pressed while another command was in
        # flight, sent in order once it is final, see _queue_command
        self._command_queue = []
        # The wakeups sent ahead of the queue ({"attempts", "action_id"}) and
        # when one last went through, see _vehicle_asleep
        self._wakeup = None
        self._woken_at = None
        # When waking the vehicle last failed for good, see activity
        self._unreachable_at = None

    async def _async_update_data(self) -> dict[str, Any] | None:
        """ Update vehicle data, first reporting watched commands that went quiet. """
        self._check_unconfirmed_commands()
        return await super()._async_update_data()

    async def after_async_update_data(self, new_data: dict[str, Any]) -> None:
        """ Upstream's work on fresh data, then the queue and the automatic clear. """
        self._check_landed_commands(new_data)
        await super().after_async_update_data(new_data)
        if self.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            # Before the automatic clear, which leaves the vehicle alone
            # while anything is queued or in flight.
            if self._command_queue:
                # self.data still holds the previous cycle here.
                await self._send_queued_commands(new_data)
            await self._auto_clear_preconditioning_programs(new_data)

    @callback
    def apply_mqtt_event(self, event: dict[str, Any]) -> None:
        """ Upstream's handling of an MQTT event, then book WakeUps its timestamp shows to have worked. """
        super().apply_mqtt_event(event)
        if self._check_landed_commands():
            self.async_update_listeners()

    async def send_command(self, name: str, service: str, message: dict[str, Any], retry_on_timeout: bool = False, internal: bool = False) -> str:
        """ Send a command to the vehicle and return its action id.

        With retry_on_timeout the command is kept so it can be sent once more if
        the vehicle was asleep. Only use it for commands that set state and can
        therefore be sent twice without doing something twice.

        internal marks a command the integration sent by itself and retries by
        itself, so its failures are not notified one by one.
        """
        if self.pending_action and not internal:
            # Otherwise a refused press leaves no trace but a toast, and
            # nothing at all when a script or automation pressed it.
            self._add_history_note(name, COMMAND_STATUS_REFUSED_PENDING)
        running = self.preconditioning_is_running
        # Raises while another command is pending, and when the command was not sent.
        await super().send_command(name, service, message)
        # Nothing runs between the command being booked and these lines, so no
        # status of it can have come in yet.
        action_id = self._pending_action_id
        command = self._commands_history[action_id]
        if internal:
            command["internal"] = True
        if retry_on_timeout:
            command["retry"] = {"service": service, "message": deepcopy(message), "sent_while_running": running}
        return action_id

    async def update_command_history(self, action_id: str, update: str | None = None, result_code: str | None = None) -> None:
        """ Update command history.

        result_code is the code as the platform sent it, before resp_data
        turned it into a failure reason; it decides whether the user is told.
        """
        command = self._commands_history.get(action_id)
        # Books the update, disables a command the vehicle does not support
        # and ends the pending wait at a final status.
        await super().update_command_history(action_id, update)
        if command is None:
            return
        if update:
            name = command["name"]
            landed = (
                update not in COMMAND_STATUS_STILL_IN_PROGRESS
                and update not in COMMAND_STATUS_SUCCESS
                and update != "not_compatible"
                and self._programs_landed(command)
            )
            if landed:
                # The vehicle reports the programs: nothing to resend or report.
                command.pop("retry", None)
                self._book_landed(command)
            elif self._is_wakeup(command):
                if update in COMMAND_STATUS_SUCCESS:
                    self._vehicle_woke()
                elif update not in COMMAND_STATUS_STILL_IN_PROGRESS and update != "not_compatible" and self._vehicle_sent_data_since(command["sent_at"]):
                    # The vehicle answered with data, whatever the platform says.
                    landed = True
                    self._book_landed(command, COMMAND_STATUS_WOKEN)
            will_resend = update == "300" and "retry" in command
            if will_resend:
                age = (get_datetime() - command["sent_at"]).total_seconds()
                if age > COMMAND_RETRY_MAX_AGE:
                    # The platform reported the timeout long after the command
                    # was sent. Its payload is stale by now: resending it wrote
                    # programs from the day before.
                    command.pop("retry")
                    will_resend = False
                    _LOGGER.warning("Command '%s' to vehicle '%s' timed out %s minutes after it was sent, it is not sent again because its payload is out of date", name, self._vehicle["vin"], int(age // 60))
            if will_resend:
                # The vehicle was asleep and the command went nowhere. The platform
                # already tried to wake it, so send the same command once more rather
                # than a wakeup of our own, which is rate limited and drains the
                # service battery.
                retry = command.pop("retry")
                command["resend_pending"] = True
                _LOGGER.warning("Command '%s' to vehicle '%s' timed out, sending it once more in %ss", name, self._vehicle["vin"], COMMAND_RETRY_DELAY)
                self._stellantis.do_async(self._resend_command(action_id, retry), COMMAND_RETRY_DELAY, wait=False)
            notify_code = result_code if result_code is not None else update
            if update in COMMAND_STATUS_SUCCESS:
                self._dismiss_notification(self._command_notification_id(name))
            elif notify_code in COMMAND_STATUS_NOTIFY and not will_resend and not landed and not command.get("internal") and not self._unconfirmed_reported(action_id):
                # Internal commands retry by themselves and report when they give up.
                # A command already reported as unconfirmed is not reported twice
                # when its timeout turns up late.
                self._notify_command_failed(name, update)
            if self._auto_clear_action_id is not None:
                self._settle_auto_clear()
            self.async_update_listeners()
        if self._command_queue:
            await self._send_queued_commands()

    @property
    def preconditioning_data(self):
        """ Preconditioning data of the vehicle, from the last completed update. """
        return self.get_preconditioning_data()

    def get_preconditioning_data(self, data = None):
        """ Preconditioning data of data, or of the last completed update.

        The API spells the key with two n on some vehicles, one on others, or
        sends both. data is passed during an update, when self.data still holds
        the previous cycle.
        """
        if data is None:
            data = self.data or {}
        section = data.get("preconditionning") or data.get("preconditioning") or {}
        return section.get("airConditioning") or {}

    def get_preconditioning_is_running(self, data = None):
        """ Preconditioning running state of data, or of the last completed update. """
        return self.get_preconditioning_data(data).get("status") == "Enabled"

    @property
    def preconditioning_is_running(self):
        """ Preconditioning running state. """
        return self.get_preconditioning_is_running()

    def get_spent_program_slots(self, data = None, use_override = True):
        """ Slots set for today whose time has already passed. """
        return self._today_program_slots(data, use_override, spent = True)

    def get_pending_program_slots(self, data = None, use_override = True):
        """ Slots set for today whose time has not passed yet. """
        return self._today_program_slots(data, use_override, spent = False)

    def _today_program_slots(self, data, use_override, spent):
        """ Enabled slots set for today, those whose time has passed or those still to come. """
        now = get_datetime()
        programs = self.get_programs(data, use_override)
        result = []
        for slot in PRECONDITIONING_PROGRAM_SLOTS:
            program = programs[f"program{slot}"]
            program_time = preconditioning_program_time(program)
            if not program["on"] or program_time is None or not program["day"][now.weekday()]:
                continue
            if ((program_time.hour, program_time.minute) <= (now.hour, now.minute)) == spent:
                result.append(slot)
        return result

    @property
    def spent_program_slots(self):
        """ Slots set for today whose time has already passed. """
        return self.get_spent_program_slots()

    def get_preconditioning_programs_are_set(self, data = None, use_override = True):
        """ True while at least one slot holds something other than the placeholder. """
        for program in self.get_programs(data, use_override).values():
            if program["on"] or any(program["day"]) or preconditioning_program_time(program) is not None:
                return True
        return False

    @property
    def preconditioning_programs_are_set(self):
        """ True while at least one slot holds something other than the placeholder. """
        return self.get_preconditioning_programs_are_set()

    @property
    def pending_action(self) -> bool:
        """ Pending action. """
        if self._pending_action_id is None:
            return False
        pending_command = self._commands_history.get(self._pending_action_id)
        if not pending_command:
            return False
        if not pending_command["updates"]:
            return (get_datetime() - pending_command["sent_at"]).total_seconds() < PENDING_ACTION_UNHEARD_TIMEOUT
        last = pending_command["updates"][-1]
        # A final status, including one booked here such as "unconfirmed",
        # ends the wait. Accepted and Forwarded keep it up for longer: the
        # vehicle can take minutes from there to act on the command.
        if last["info"] not in COMMAND_STATUS_STILL_IN_PROGRESS:
            return False
        return (get_datetime() - last["date"]).total_seconds() < PENDING_ACTION_IN_PROGRESS_TIMEOUT

    def _command_in_flight(self):
        """ Whether a command is pending or about to be resent after a timeout. """
        if self.pending_action:
            return True
        return any(isinstance(command, dict) and command.get("resend_pending") for command in self._commands_history.values())

    def _add_history_note(self, name, status):
        """ A command-status entry for a command that was not sent (refused, queued, dropped). """
        now = get_datetime()
        self._commands_history[f"note_{now.isoformat()}_{len(self._commands_history)}"] = {"name": name, "updates": [{"info": status, "date": now}]}
        self._prune_command_history()
        self.async_update_listeners()

    def _final_command(self, action_id):
        """ The command that carries on for action_id: itself, or its resend. """
        seen = set()
        command = self._commands_history.get(action_id)
        while command is not None and command.get("resent_as") and action_id not in seen:
            seen.add(action_id)
            action_id = command["resent_as"]
            command = self._commands_history.get(action_id)
        return command

    def _command_last_activity(self, command):
        """ When anything was last heard of command. """
        return command["updates"][-1]["date"] if command["updates"] else command["sent_at"]

    def _command_outcome(self, action_id):
        """ "in_progress", "complete" or "failed" for action_id, following resends.

        A command nothing has been heard of for PRECONDITIONING_PROGRAMS_OVERRIDE_TTL
        counts as failed, and so does one that has dropped out of the history.
        """
        command = self._final_command(action_id)
        if command is None:
            return "failed"
        if command.get("resend_pending"):
            return "in_progress"
        if command.get("landed"):
            return "complete"
        last = command["updates"][-1]["info"] if command["updates"] else None
        if last in COMMAND_STATUS_SUCCESS:
            return "complete"
        if last is None or last in COMMAND_STATUS_STILL_IN_PROGRESS:
            if (get_datetime() - self._command_last_activity(command)).total_seconds() > PRECONDITIONING_PROGRAMS_OVERRIDE_TTL:
                return "failed"
            return "in_progress"
        return "failed"

    def _watch_unconfirmed(self, action_id):
        """ Report action_id if it never gets a final status, see _check_unconfirmed_commands. """
        command = self._commands_history.get(action_id)
        if command is not None:
            command["watch"] = True

    def _check_unconfirmed_commands(self):
        """ Report watched commands that went quiet without a final status.

        A program write the platform accepted and then never reported on again
        would otherwise only show in the program entities falling back, and the
        user would not learn that the programmed preconditioning will not
        happen. Runs on every update, whether or not the vehicle sent anything.
        """
        for action_id, command in list(self._commands_history.items()):
            if not isinstance(command, dict) or not command.get("watch"):
                continue
            outcome = self._command_outcome(action_id)
            if outcome == "in_progress":
                continue
            command.pop("watch")
            final = self._final_command(action_id)
            last = final["updates"][-1]["info"] if final and final["updates"] else None
            if outcome == "complete" or final is None or not (last is None or last in COMMAND_STATUS_STILL_IN_PROGRESS):
                # Completed, or its final status was reported when it came in.
                continue
            if self._programs_landed(final):
                self._book_landed(final)
                self.async_update_listeners()
                continue
            _LOGGER.warning("Command '%s' to vehicle '%s' was never confirmed, the vehicle may not have received it", command["name"], self._vehicle["vin"])
            final["updates"].append({"info": COMMAND_STATUS_UNCONFIRMED, "date": get_datetime()})
            for chained in self._command_chain(action_id):
                chained["unconfirmed_reported"] = True
            if not command.get("internal"):
                self._notify_command_failed(command["name"], COMMAND_STATUS_UNCONFIRMED, "program_unconfirmed")
            self.async_update_listeners()

    def _programs_landed(self, command, data = None):
        """ Whether the vehicle data shows the programs a program write or clear sent.

        Enabled slots must match exactly, disabled ones must be off. A start
        is not covered: what it does is a session, not programs.
        """
        message = command.get("message") or {}
        if command.get("service") != PRECONDITIONING_SERVICE or message.get("asap") != PRECONDITIONING_PROGRAM_ASAP:
            return False
        if "programs" not in self.get_preconditioning_data(data):
            # No program data at all: everything would read as cleared.
            return False
        held = self.get_programs(data, use_override = False)
        for key, written in (message.get("programs") or {}).items():
            have = held.get(key)
            if have is None:
                return False
            if written.get("on"):
                if not have["on"] or (list(have["day"]), have["hour"], have["minute"]) != (list(written["day"]), written["hour"], written["minute"]):
                    return False
            elif have["on"]:
                return False
        return True

    def _book_landed(self, command, status = COMMAND_STATUS_LANDED):
        """ Book a failed command as done after all.

        COMMAND_STATUS_LANDED: a program write or clear whose programs are in
        the vehicle data. COMMAND_STATUS_WOKEN: a WakeUp after which the
        vehicle sent data.
        """
        command["landed"] = True
        command.pop("watch", None)
        command["updates"].append({"info": status, "date": get_datetime()})
        if status == COMMAND_STATUS_WOKEN:
            _LOGGER.info("Command '%s' to vehicle '%s' ended without Complete, but the vehicle has sent data since, so it is awake", command["name"], self._vehicle["vin"])
        else:
            _LOGGER.info("Command '%s' to vehicle '%s' ended without Complete, but the vehicle reports its programs", command["name"], self._vehicle["vin"])
        self._dismiss_notification(self._command_notification_id(command["name"]))

    def _check_landed_commands(self, data = None):
        """ Book recent failed program writes whose programs the vehicle data shows, and failed WakeUps it shows to have worked.

        data is the vehicle data of an update in progress, else self.data
        is used. Returns whether anything was booked.
        """
        now = get_datetime()
        booked = False
        for command in list(self._commands_history.values()):
            if not isinstance(command, dict) or "sent_at" not in command or command.get("landed") or command.get("resent_as") or command.get("resend_pending"):
                continue
            if (now - command["sent_at"]).total_seconds() > COMMAND_LANDED_WINDOW:
                continue
            last = command["updates"][-1]["info"] if command["updates"] else None
            if last is None or last in COMMAND_STATUS_STILL_IN_PROGRESS or last in COMMAND_STATUS_SUCCESS or last == "not_compatible":
                continue
            if self._is_wakeup(command):
                if self._vehicle_sent_data_since(command["sent_at"], data):
                    self._book_landed(command, COMMAND_STATUS_WOKEN)
                    booked = True
            elif self._programs_landed(command, data):
                self._book_landed(command)
                booked = True
        return booked

    @property
    def activity(self):
        """ What the integration is doing with the vehicle right now, for the activity sensor.

        Returns (state, attributes). States, most pressing first: "waking"
        (a WakeUp is on its way), "sending" (a command is on its way),
        "waiting" (commands queued), "preconditioning" (a session runs),
        "unreachable" (waking failed, for ACTIVITY_RESULT_KEEP), "failed" (a
        command finally failed, as long), "programmed" (an enabled program
        is still to come), "idle". The attribute "steps" lists the command
        history of the last ACTIVITY_STEPS_WINDOW, newest first, with the
        raw status code so that a dashboard can word it.
        """
        now = get_datetime()
        attributes = {"steps": self._activity_steps(now)}
        pending = self._commands_history.get(self._pending_action_id) if self.pending_action else None
        if pending is None:
            pending = next((command for command in self._commands_history.values() if isinstance(command, dict) and command.get("resend_pending")), None)
        if self._command_queue:
            attributes["waiting"] = [queued["name"] for queued in self._command_queue]
        if pending is not None:
            last = pending["updates"][-1]["info"] if pending["updates"] else None
            attributes["command"] = pending["name"]
            attributes["status"] = last
            if self._is_wakeup(pending):
                attributes["attempt"] = self._wakeup["attempts"] if self._wakeup else 1
                attributes["attempts_max"] = PRECONDITIONING_WAKEUP_ATTEMPTS if self._wakeup else 1
                return "waking", attributes
            return "sending", attributes
        if self._command_queue:
            return "waiting", attributes
        if self.preconditioning_is_running:
            return "preconditioning", attributes
        if self._unreachable_at is not None and (now - self._unreachable_at).total_seconds() < ACTIVITY_RESULT_KEEP:
            return "unreachable", attributes
        failed = self._recent_failure(now)
        if failed is not None:
            attributes["command"], attributes["status"] = failed
            return "failed", attributes
        next_program = self._next_program_time(now)
        if next_program is not None:
            attributes["next_program"] = next_program.isoformat()
            return "programmed", attributes
        return "idle", attributes

    def _activity_steps(self, now):
        """ The command history of the last ACTIVITY_STEPS_WINDOW, newest first. """
        steps = []
        for command in self._commands_history.values():
            if not isinstance(command, dict):
                continue
            for update in command["updates"]:
                if (now - update["date"]).total_seconds() <= ACTIVITY_STEPS_WINDOW:
                    status = update["info"]
                    label = self.get_translation(f"component.stellantis_vehicles.entity.sensor.command_status.state.{status}", status)
                    steps.append((update["date"], len(steps), {"time": update["date"].isoformat(), "command": command["name"], "status": status, "label": label}))
        # Same time: the one booked later first.
        steps.sort(key = lambda step: (step[0], step[1]), reverse = True)
        return [step for _, _, step in steps[:ACTIVITY_STEPS_MAX]]

    def _recent_failure(self, now):
        """ (name, status) of the newest command if it finally failed within ACTIVITY_RESULT_KEEP. """
        newest = None
        for command in self._commands_history.values():
            if not isinstance(command, dict) or not command["updates"] or command.get("internal"):
                continue
            update = command["updates"][-1]
            if newest is None or update["date"] > newest[0]:
                newest = (update["date"], command["name"], update["info"], command)
        if newest is None or (now - newest[0]).total_seconds() >= ACTIVITY_RESULT_KEEP:
            return None
        date, name, status, command = newest
        if command.get("landed") or command.get("resend_pending") or command.get("resent_as"):
            return None
        if status in COMMAND_STATUS_NOTIFY or status in (COMMAND_STATUS_UNCONFIRMED, COMMAND_STATUS_QUEUE_DROPPED, COMMAND_STATUS_REFUSED_PENDING):
            return name, status
        return None

    def _next_program_time(self, now):
        """ When the next enabled program is due, within a week, or None. """
        best = None
        for program in self.get_programs().values():
            program_time = preconditioning_program_time(program)
            if not program["on"] or program_time is None:
                continue
            for days_ahead in range(8):
                day = now + timedelta(days = days_ahead)
                if not program["day"][day.weekday()]:
                    continue
                due = day.replace(hour = program_time.hour, minute = program_time.minute, second = 0, microsecond = 0)
                if due > now:
                    best = due if best is None or due < best else best
                    break
        return best

    def _command_chain(self, action_id):
        """ The command for action_id and its resends, in order. """
        chain = []
        command = self._commands_history.get(action_id)
        while command is not None and command not in chain:
            chain.append(command)
            command = self._commands_history.get(command.get("resent_as"))
        return chain

    def _unconfirmed_reported(self, action_id):
        """ Whether action_id was already reported as never confirmed. """
        command = self._commands_history.get(action_id)
        return bool(command and command.get("unconfirmed_reported"))

    def _command_notification_id(self, name):
        """ One notification per vehicle and command, replaced rather than stacked. """
        slug = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")
        return f"{DOMAIN}_{self._vehicle['vin'].lower()}_{slug}"

    def _vehicle_display_name(self):
        """ The device name the user gave the vehicle, or its VIN. """
        try:
            # Not registry.async_get_device: deprecated (HA 2027.8), and its
            # replacement is missing from the oldest HA this supports.
            identifier = (DOMAIN, self._vehicle["vin"], self._vehicle["type"])
            for device in dr.async_entries_for_config_entry(dr.async_get(self._hass), self.config_entry.entry_id):
                if identifier in device.identifiers and (device.name_by_user or device.name):
                    return device.name_by_user or device.name
        except Exception:
            _LOGGER.debug("Could not look up the device name of vehicle '%s'", self._vehicle["vin"])
        return self._vehicle["vin"]

    def _notify_command_failed(self, name, status, translation_key = "command_error"):
        """ Tell the user that command name finally failed with status. """
        label = self.get_translation(f"component.stellantis_vehicles.entity.sensor.command_status.state.{status}", status)
        details = f"{self._vehicle_display_name()}: {name}: {label}"
        self._stellantis.do_async(self._stellantis.hass_notify(translation_key, self._command_notification_id(name), details), wait=False)

    def _dismiss_notification(self, notification_id):
        """ Dismiss a notification this coordinator created, if it is there. """
        dismiss = getattr(self._stellantis, "hass_dismiss_notification", None)
        if dismiss:
            dismiss(notification_id)

    async def _resend_command(self, action_id: str, retry: dict[str, Any]) -> None:
        """ Resend a timed out command. Runs in the background, so failures are logged, not raised. """
        original = self._commands_history.get(action_id)
        if original is None:
            return
        name = original["name"]
        service, message = retry["service"], retry["message"]
        # Program writes and clears carry asap "deactivate", which stops a
        # running session. One sent while nothing ran must not stop a session
        # that has started since. The clear button pressed during a run is
        # meant to stop it, so that one is still resent.
        if (
            service == PRECONDITIONING_SERVICE
            and message.get("asap") == PRECONDITIONING_PROGRAM_ASAP
            and not retry.get("sent_while_running")
            and self.preconditioning_is_running
        ):
            _LOGGER.warning("Preconditioning started on vehicle '%s' since command '%s' was sent, it is not sent again because that would stop the session", self._vehicle["vin"], name)
            self._command_resend_failed(original)
            return
        try:
            new_action_id = await self.send_command(name, service, message, internal = original.get("internal", False))
        except Exception as err:
            _LOGGER.warning("Could not resend command '%s' to vehicle '%s': %s", name, self._vehicle["vin"], err)
            self._command_resend_failed(original)
            return
        # resend_pending is dropped only now: until the resend is out, the
        # command is still in progress (see _command_outcome).
        original["resent_as"] = new_action_id
        original.pop("resend_pending", None)

    def _command_resend_failed(self, original):
        """ The resend of original did not go out: its timeout is final after all. """
        original.pop("resend_pending", None)
        if not original.get("internal"):
            self._notify_command_failed(original["name"], "300")
        if self._auto_clear_action_id is not None:
            self._settle_auto_clear()
        self.async_update_listeners()
        if self._command_queue:
            self._stellantis.do_async(self._send_queued_commands(), wait=False)

    @rate_limit(6, 1200) # 6 per 20 min
    async def send_wakeup_command(self, button_name, internal = False):
        """ Send wakeup command to the vehicle. """
        return await self.send_command(button_name, WAKEUP_SERVICE, {"action": "state"}, internal = internal)

    def get_programs(self, data = None, use_override = True):
        """ Get current preconditioning programs, of data or of the last completed update.

        Without use_override this is what the vehicle reports, ignoring what was
        last written and not confirmed yet.
        """
        default_programs = {
           "program1": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
           "program2": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
           "program3": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
           "program4": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0}
        }
        for program in self.get_preconditioning_data(data).get("programs") or []:
            if program:
                occurence = program.get("occurence")
                date = time_from_pt_string(program["start"]) if program.get("start") else None
                if occurence and occurence.get("day") and date is not None:
                    config = {
                        "day": [
                            int("Mon" in occurence["day"]),
                            int("Tue" in occurence["day"]),
                            int("Wed" in occurence["day"]),
                            int("Thu" in occurence["day"]),
                            int("Fri" in occurence["day"]),
                            int("Sat" in occurence["day"]),
                            int("Sun" in occurence["day"])
                        ],
                        "hour": date.hour,
                        "minute": date.minute,
                        "on": int(program["enabled"])
                    }
                    default_programs["program" + str(program["slot"])] = config
                    self._dropped_programs.discard(program.get("slot"))
                elif program.get("slot") not in self._dropped_programs:
                    # A program without a weekday recurrence or without a readable
                    # start time cannot be represented here, so it is replaced by the
                    # disabled placeholder. Every preconditioning command posts
                    # the full set of programs back to the vehicle, which means
                    # such a program is deleted the next time any of them is sent.
                    self._dropped_programs.add(program.get("slot"))
                    _LOGGER.warning("Preconditioning program %s of vehicle '%s' has no weekday recurrence or no start time and cannot be read, it will be deleted by the next preconditioning command: %s", program.get("slot"), self._vehicle["vin"], program)
        if self._programs_override and use_override:
            if default_programs == self._programs_override or not self._programs_override_is_current():
                self._programs_override = None
                self._programs_override_at = None
                self._programs_override_action_id = None
            else:
                return deepcopy(self._programs_override)
        return default_programs

    def _programs_override_is_current(self):
        """ Whether the last written programs still stand in for the vehicle data.

        They do while the command that wrote them is in progress, including a
        pending resend, and for a while after it completed, until the vehicle
        reports them. Once it has finally failed they do not: the vehicle still
        holds the old programs, and the entities must say so.
        """
        action_id = self._programs_override_action_id
        if action_id is None:
            return (get_datetime() - self._programs_override_at).total_seconds() <= PRECONDITIONING_PROGRAMS_OVERRIDE_TTL
        outcome = self._command_outcome(action_id)
        if outcome == "failed":
            return False
        if outcome == "complete":
            command = self._final_command(action_id)
            return (get_datetime() - self._command_last_activity(command)).total_seconds() <= PRECONDITIONING_PROGRAMS_OVERRIDE_TTL
        return True

    def _set_programs_override(self, programs, action_id):
        """ Answer with programs until the vehicle reports them, see get_programs. """
        self._programs_override = deepcopy(programs)
        self._programs_override_at = get_datetime()
        self._programs_override_action_id = action_id

    @property
    def programs_unconfirmed(self):
        """ True while the program entities show a write the vehicle has not reported yet. """
        self.get_programs()
        return self._programs_override is not None

    async def send_preconditioning_command(self, button_name, action):
        """ Send preconditioning command to the vehicle.

        A start pressed while another command is in flight waits for it and is
        then sent, instead of being refused (see _queue_command). Sent while a
        program write was still being applied it was answered "Duplicate" and
        did nothing. A stop pressed meanwhile cancels the waiting start.
        """
        if action == "activate" and (self._command_in_flight() or self._command_queue or self._vehicle_asleep()):
            await self._queue_command("start", button_name)
            return
        if action != "activate" and self._drop_queued_commands(("start",), button_name):
            if not self.preconditioning_is_running:
                return
        await self.send_command(button_name, PRECONDITIONING_SERVICE, {"asap": action, "programs": self.get_programs()})

    async def _queue_command(self, kind, name, **extra):
        """ Queue a preconditioning command behind the command in flight.

        Pressed while another command is still on its way, a start, a program
        write or the clear button waits for it and goes out as soon as it is
        final, rather than being refused. A wakeup followed by a write is the
        natural sequence, and the vehicle can fall asleep again within minutes
        of a wakeup, so the write must follow its Complete at once. The
        payload is built when the command is sent, from the programs as they
        stand then.

        A vehicle whose data is old is asleep: the queue is then preceded by
        up to PRECONDITIONING_WAKEUP_ATTEMPTS wakeups, see _send_queued_commands.
        """
        if not self._command_queue:
            self._stellantis.do_async(self._check_command_queue(), PRECONDITIONING_QUEUE_CHECK, wait=False)
        if kind == "start":
            # Pressed twice, it is still one start.
            self._command_queue = [queued for queued in self._command_queue if queued["kind"] != "start"]
        self._command_queue.append({"kind": kind, "name": name, "queued_at": get_datetime(), **extra})
        behind = self._commands_history.get(self._pending_action_id) if self._pending_action_id else None
        _LOGGER.info("Command '%s' to vehicle '%s' waits for '%s' to finish", name, self._vehicle["vin"], behind["name"] if behind else "the command before it or a wakeup")
        self._add_history_note(name, COMMAND_STATUS_QUEUED)
        if not self._command_in_flight():
            # Nothing to wait for but a wakeup: start it now.
            await self._send_queued_commands()

    def _vehicle_time(self, data = None):
        """ The newest time stamp the vehicle put on its data or MQTT events, or None.

        data is the vehicle data of an update in progress, else self.data
        is used.
        """
        if data is None:
            data = self.data or {}
        times = [parse_timestamp(data.get("updatedAt")), parse_timestamp((self._mqtt_state or {}).get("timestamp"))]
        times = [t for t in times if t is not None]
        return max(times) if times else None

    def _vehicle_sent_data_since(self, moment, data = None):
        """ Whether the vehicle has stamped data later than moment, however late it arrived. """
        newest = self._vehicle_time(data)
        return newest is not None and newest > moment

    def _vehicle_asleep(self, data = None):
        """ Whether the vehicle data is so old that the vehicle is asleep.

        Unknown data age counts as awake: no wakeup on a guess.
        """
        if self._woken_at is not None and (get_datetime() - self._woken_at).total_seconds() < PRECONDITIONING_WAKEUP_DATA_AGE:
            return False
        newest = self._vehicle_time(data)
        if newest is None:
            return False
        return (get_datetime() - newest).total_seconds() > PRECONDITIONING_WAKEUP_DATA_AGE

    @staticmethod
    def _is_wakeup(command):
        return isinstance(command, dict) and command.get("service") == WAKEUP_SERVICE

    def _vehicle_woke(self):
        """ A WakeUp went through, ours or the user's: commands in the next minutes need none. """
        self._woken_at = get_datetime()
        self._dismiss_notification(self._command_notification_id("vehicle_unreachable"))
        self._unreachable_at = None

    async def _wake_before_queue(self, data = None):
        """ Wake the vehicle ahead of the queue; True once it is awake or cannot be woken by us.

        Called when nothing is in flight. One WakeUp at a time, up to
        PRECONDITIONING_WAKEUP_ATTEMPTS in a row, stopping at the first that
        completes, or as soon as the vehicle has sent data stamped after the
        first of them: a WakeUp can end Timeout although the vehicle woke
        (see COMMAND_STATUS_WOKEN). When all of them fail, the queue waits
        PRECONDITIONING_WAKEUP_GRACE more for such data, which can arrive
        late; then it is dropped and the user is told once. A rate limited
        WakeUp leaves the waking to the platform. data is the vehicle data of
        an update in progress.
        """
        if self._wakeup is not None:
            command = self._commands_history.get(self._wakeup["action_id"])
            last = command["updates"][-1]["info"] if command and command["updates"] else None
            since = self._wakeup["since"]
            woken_by_user = self._woken_at is not None and self._woken_at >= since
            if last in COMMAND_STATUS_SUCCESS or woken_by_user or self._vehicle_sent_data_since(since, data):
                if last not in COMMAND_STATUS_SUCCESS:
                    _LOGGER.info("Vehicle '%s' has sent data since the first WakeUp, it is awake", self._vehicle["vin"])
                self._wakeup = None
                self._vehicle_woke()
                return True
            if self._wakeup["attempts"] >= PRECONDITIONING_WAKEUP_ATTEMPTS:
                attempts = self._wakeup["attempts"]
                now = get_datetime()
                if self._wakeup.get("gave_up_at") is None:
                    # No more WakeUps: they cost rate limit and service battery,
                    # and the vehicle may well be awake with its data on the way.
                    self._wakeup["gave_up_at"] = now
                    _LOGGER.warning("Vehicle '%s' did not answer %s WakeUps, the waiting commands wait %s minutes more for its data", self._vehicle["vin"], attempts, PRECONDITIONING_WAKEUP_GRACE // 60)
                    self.async_update_listeners()
                    return False
                if (now - self._wakeup["gave_up_at"]).total_seconds() < PRECONDITIONING_WAKEUP_GRACE:
                    return False
                self._wakeup = None
                names = [queued["name"] for queued in self._command_queue]
                _LOGGER.warning("Vehicle '%s' did not wake up after %s attempts, not sent: %s", self._vehicle["vin"], attempts, ", ".join(names))
                for name in names:
                    self._add_history_note(name, COMMAND_STATUS_QUEUE_DROPPED)
                self._command_queue = []
                self._unreachable_at = now
                self.async_update_listeners()
                details = f"{self._vehicle_display_name()}: {', '.join(names)} ({attempts}x WakeUp: {self.get_translation(f'component.stellantis_vehicles.entity.sensor.command_status.state.{last}', last)})"
                self._stellantis.do_async(self._stellantis.hass_notify("vehicle_unreachable", self._command_notification_id("vehicle_unreachable"), details), wait=False)
                return False
        elif not self._vehicle_asleep(data):
            return True
        attempts = self._wakeup["attempts"] + 1 if self._wakeup else 1
        since = self._wakeup["since"] if self._wakeup else get_datetime()
        name = self.get_translation("component.stellantis_vehicles.entity.button.wakeup.name", "WakeUp")
        try:
            action_id = await self.send_wakeup_command(name, internal = True)
        except RateLimitException:
            _LOGGER.warning("WakeUp for vehicle '%s' is rate limited, sending the waiting commands without it", self._vehicle["vin"])
            self._wakeup = None
            self._woken_at = get_datetime()
            return True
        except Exception as err:
            _LOGGER.warning("Could not send a WakeUp to vehicle '%s': %s", self._vehicle["vin"], err)
            action_id = None
        _LOGGER.info("Vehicle '%s' is asleep, WakeUp %s of %s before the waiting commands", self._vehicle["vin"], attempts, PRECONDITIONING_WAKEUP_ATTEMPTS)
        self._wakeup = {"attempts": attempts, "action_id": action_id, "since": since}
        self.async_update_listeners()
        if action_id is None and attempts < PRECONDITIONING_WAKEUP_ATTEMPTS:
            return await self._wake_before_queue(data)
        return False

    def _drop_queued_commands(self, kinds, by):
        """ Drop the queued commands of the given kinds, return whether there were any. """
        dropped = [queued for queued in self._command_queue if queued["kind"] in kinds]
        if not dropped:
            return False
        self._command_queue = [queued for queued in self._command_queue if queued["kind"] not in kinds]
        for queued in dropped:
            _LOGGER.info("Waiting command '%s' to vehicle '%s' cancelled by '%s'", queued["name"], self._vehicle["vin"], by)
            self._add_history_note(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
        return True

    async def _check_command_queue(self):
        """ Send the queue once nothing is in flight, checking again until it is empty. """
        if not self._command_queue:
            return
        await self._send_queued_commands()
        if self._command_queue:
            self._stellantis.do_async(self._check_command_queue(), PRECONDITIONING_QUEUE_CHECK, wait=False)

    async def _send_queued_commands(self, data = None):
        """ Send the next queued command if nothing is in flight, drop those that waited too long.

        While the vehicle is being woken the wakeups decide when the queue is
        given up, see _wake_before_queue. data is the vehicle data of an
        update in progress.
        """
        now = get_datetime()
        expired = [] if self._wakeup is not None else [queued for queued in self._command_queue if (now - queued["queued_at"]).total_seconds() > PRECONDITIONING_QUEUE_MAX_WAIT]
        for queued in expired:
            self._command_queue.remove(queued)
            _LOGGER.warning("Command '%s' to vehicle '%s' waited %s minutes for the command before it and was not sent", queued["name"], self._vehicle["vin"], PRECONDITIONING_QUEUE_MAX_WAIT // 60)
            self._add_history_note(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
            self._notify_command_failed(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
        if not self._command_queue or self._command_in_flight():
            return
        if not await self._wake_before_queue(data):
            return
        if not self._command_queue:
            return
        # Taken off before sending, so a second caller cannot send it twice.
        # The next one waits for this one to be final.
        queued = self._command_queue.pop(0)
        try:
            if queued["kind"] == "start":
                await self.send_command(queued["name"], PRECONDITIONING_SERVICE, {"asap": "activate", "programs": self.get_programs()})
            elif queued["kind"] == "programs":
                await self._send_programs(queued["name"], queued["updates"])
            else:
                await self._send_programs_clear(queued["name"])
        except Exception as err:
            _LOGGER.warning("Could not send the waiting command '%s' to vehicle '%s': %s", queued["name"], self._vehicle["vin"], err)
            self._add_history_note(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
            self._notify_command_failed(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)

    async def send_preconditioning_program(self, button_name, slot, day, hour, minute, on):
        """ Write one preconditioning program slot to the vehicle. """
        await self.send_preconditioning_programs(button_name, [(slot, day, hour, minute, on)])

    async def send_preconditioning_programs(self, button_name, updates):
        """ Write preconditioning program slots to the vehicle.

        The vehicle stores all four slots in a single payload, so the slots that
        are not being written are read back and posted unchanged. Several slots
        are written in one command rather than one command each: the vehicle does
        not reliably act on a second command sent moments after the first.

        While another command is in flight the write is queued, see
        _queue_command. It is checked now, so a call that cannot be written
        still fails at once.
        """
        self._check_program_updates(updates)
        if self._command_in_flight() or self._command_queue or self._vehicle_asleep():
            await self._queue_command("programs", button_name, updates = deepcopy(updates))
            return
        await self._send_programs(button_name, updates)

    def _check_program_updates(self, updates):
        """ Refuse program updates that cannot be written. """
        if self.preconditioning_is_running:
            _LOGGER.warning("Preconditioning is running on vehicle '%s', the programs were not written", self._vehicle["vin"])
            raise ServiceValidationError(
                translation_domain = DOMAIN,
                translation_key = "preconditioning_program_running"
            )
        for slot, day, hour, minute, on in updates:
            if on and preconditioning_program_time({"hour": hour, "minute": minute}) is None:
                raise ServiceValidationError(
                    translation_domain = DOMAIN,
                    translation_key = "preconditioning_program_time_missing"
                )
            if on and not any(day):
                raise ServiceValidationError(
                    translation_domain = DOMAIN,
                    translation_key = "preconditioning_program_days_missing"
                )

    async def _send_programs(self, button_name, updates):
        """ Write program updates to the vehicle now, on top of the programs as they stand. """
        self._check_program_updates(updates)
        programs = self.get_programs()
        for slot, day, hour, minute, on in updates:
            programs[f"program{slot}"] = {"day": day, "hour": hour, "minute": minute, "on": int(on)}
        action_id = await self.send_command(button_name, PRECONDITIONING_SERVICE, {"asap": PRECONDITIONING_PROGRAM_ASAP, "programs": programs}, True)
        self._set_programs_override(programs, action_id)
        self._watch_unconfirmed(action_id)
        # New programs: earlier failed clears say nothing about clearing these.
        self._reset_auto_clear()

    async def send_preconditioning_programs_clear(self, button_name, slots = None, data = None, internal = False):
        """ Reset preconditioning program slots to the disabled placeholder.

        Programs recur weekly, so a program written for a one off departure keeps
        firing on that weekday. Without a slot list this clears all four.

        Unlike a program write this is allowed while preconditioning is running.
        The payload carries the same stop action the preconditioning stop button
        sends, so a press during a session cancels the session and clears the
        programs together, which is the point of pressing it then.

        internal is the automatic clear. It is not resent after a timeout,
        because it makes its own next attempt (see
        _auto_clear_preconditioning_programs), and its failures are reported
        only once it keeps failing.

        The button replaces anything still queued: it is pressed to have no
        programs and no session. Pressed while another command is in flight,
        it is queued itself, see _queue_command, and None is returned.
        """
        if not internal:
            self._drop_queued_commands(("start", "programs", "clear"), button_name)
            if self._command_in_flight() or self._vehicle_asleep():
                await self._queue_command("clear", button_name)
                return None
        return await self._send_programs_clear(button_name, slots, data, internal)

    async def _send_programs_clear(self, button_name, slots = None, data = None, internal = False):
        """ Send the clear now, see send_preconditioning_programs_clear. """
        if slots is None:
            slots = PRECONDITIONING_PROGRAM_SLOTS
        programs = self.get_programs(data)
        for slot in slots:
            programs[f"program{slot}"] = {
                "day": [0, 0, 0, 0, 0, 0, 0],
                "hour": PRECONDITIONING_PROGRAM_DISABLED_HOUR,
                "minute": PRECONDITIONING_PROGRAM_DISABLED_MINUTE,
                "on": 0
            }
        action_id = await self.send_command(button_name, PRECONDITIONING_SERVICE, {"asap": PRECONDITIONING_PROGRAM_ASAP, "programs": programs}, not internal, internal)
        self._set_programs_override(programs, action_id)
        if not internal:
            # The automatic clear reports its own failures, see _settle_auto_clear.
            self._watch_unconfirmed(action_id)
        return action_id

    async def _auto_clear_preconditioning_programs(self, new_data: dict[str, Any]) -> None:
        """ Clear the preconditioning programs once today's last slot is spent, when the switch for it is on.

        Runs only on an update that brought fresh vehicle data (see
        _async_update_data), so an asleep vehicle is not sent anything. After a
        failed attempt the next one waits, see PRECONDITIONING_AUTO_CLEAR_BACKOFF.
        """
        if not self._sensors.get("switch_clear_programs_automatically", False):
            return
        if self._command_queue or self._wakeup is not None:
            # What the user asked for goes first; a queued write resets this anyway.
            return
        if self._auto_clear_action_id is not None:
            self._settle_auto_clear()
            if self._auto_clear_action_id is not None:
                # the last attempt is still on its way
                return
        # _sensors still holds the previous cycle here, the entities update after this
        is_running = self.get_preconditioning_is_running(new_data)
        run_ended = self._sensors.get("preconditioning") == "Enabled" and not is_running
        started_moving = (new_data.get("kinetic") or {}).get("moving") and not self._sensors.get("moving")
        if not self.get_spent_program_slots(new_data, use_override = False) and not (
            started_moving and self.get_preconditioning_programs_are_set(new_data, use_override = False)
        ):
            # The vehicle itself reports nothing left to clear.
            self._reset_auto_clear()
            return
        if run_ended or started_moving:
            # The vehicle has just been seen awake: try now, whatever failed before.
            self._auto_clear_next_at = None
        if not self.get_preconditioning_programs_are_set(new_data):
            # what was last sent, a clear, has not been reported back yet
            return
        if self.programs_unconfirmed:
            # A write the vehicle has not reported yet. The clear would be built
            # from it and wipe it, so wait until the vehicle data shows it.
            return
        if not started_moving:
            if is_running:
                return
            # A slot is spent once its time has passed, whether or not the
            # vehicle ran for it: it has had its turn and would otherwise fire
            # again on the same weekday next week. But nothing is cleared while
            # another slot is still to come today: the slots of a group follow
            # each other, and a clear sent when one ends kept the vehicle from
            # starting the next one in every run measured (24 to 26 November
            # 2026). Only today's slots count, so a slot left over for another
            # weekday cannot hold the clear back.
            if self.get_pending_program_slots(new_data, use_override = False):
                return
        # The whole group in one command, any other slots with it.
        slots = PRECONDITIONING_PROGRAM_SLOTS
        if self._auto_clear_next_at is not None and get_datetime() < self._auto_clear_next_at:
            return
        reason = "preconditioning stopped" if run_ended else ("the vehicle started moving" if started_moving else "the last slot for today has passed")
        _LOGGER.debug("Clearing preconditioning program slots %s of vehicle '%s', %s (failed attempts so far: %s)", slots, self._vehicle["vin"], reason, self._auto_clear_failures)
        # Not the button's name: the command history has to show whether a
        # clear came from a press or from here.
        name = self.get_translation("component.stellantis_vehicles.entity.switch.clear_programs_automatically.name", "clear_programs_automatically")
        try:
            self._auto_clear_action_id = await self.send_preconditioning_programs_clear(name, slots, new_data, internal = True)
        except (HomeAssistantError, CommunicationError) as err:
            # Raising here would fail the whole update and discard the fresh data.
            # Nothing is lost: the slots are still spent on the next update.
            _LOGGER.warning("Could not clear the preconditioning programs of vehicle %s, retrying on the next update: %s", self._vehicle["vin"], err)

    def _settle_auto_clear(self):
        """ Book the outcome of the automatic clear in flight, once it has one. """
        action_id = self._auto_clear_action_id
        outcome = self._command_outcome(action_id)
        if outcome == "in_progress":
            return
        self._auto_clear_action_id = None
        command = self._final_command(action_id)
        self._auto_clear_last_status = command["updates"][-1]["info"] if command and command["updates"] else None
        if outcome == "complete":
            # The vehicle took it. Whether it holds is seen in the vehicle data,
            # which resets all of this once the slots are gone.
            self._auto_clear_failures = 0
            self._auto_clear_next_at = None
            self._dismiss_notification(self._auto_clear_notification_id())
            return
        self._auto_clear_failures += 1
        delay = PRECONDITIONING_AUTO_CLEAR_BACKOFF[min(self._auto_clear_failures, len(PRECONDITIONING_AUTO_CLEAR_BACKOFF)) - 1]
        self._auto_clear_next_at = get_datetime() + timedelta(seconds = delay)
        _LOGGER.warning("Clearing the preconditioning programs of vehicle '%s' failed (%s, %s in a row), trying again in %s minutes at the earliest", self._vehicle["vin"], self._auto_clear_last_status, self._auto_clear_failures, delay // 60)
        if self._auto_clear_failures == PRECONDITIONING_AUTO_CLEAR_NOTIFY_AFTER:
            name = self.get_translation("component.stellantis_vehicles.entity.switch.clear_programs_automatically.name", "clear_programs_automatically")
            label = self.get_translation(f"component.stellantis_vehicles.entity.sensor.command_status.state.{self._auto_clear_last_status}", self._auto_clear_last_status)
            details = f"{self._vehicle_display_name()}: {name}: {label} ({self._auto_clear_failures}x)"
            self._stellantis.do_async(self._stellantis.hass_notify("auto_clear_failed", self._auto_clear_notification_id(), details), wait=False)

    def _reset_auto_clear(self):
        """ Forget earlier failed automatic clears. """
        if self._auto_clear_failures or self._auto_clear_next_at is not None:
            self._dismiss_notification(self._auto_clear_notification_id())
        self._auto_clear_failures = 0
        self._auto_clear_next_at = None

    def _auto_clear_notification_id(self):
        return f"{DOMAIN}_{self._vehicle['vin'].lower()}_auto_clear_failed"

    @property
    def auto_clear_state(self):
        """ State of the automatic clear, for the attributes of its switch. """
        if self._auto_clear_action_id is not None:
            state = "sending"
        elif self._auto_clear_next_at is not None:
            state = "waiting"
        else:
            state = "idle"
        return {
            "state": state,
            "failed_attempts": self._auto_clear_failures,
            "last_status": self._auto_clear_last_status,
            "next_attempt": self._auto_clear_next_at.isoformat() if self._auto_clear_next_at else None,
            "programs_unconfirmed": self.programs_unconfirmed
        }
