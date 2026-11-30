import asyncio
import logging
import re
from datetime import datetime, timedelta, UTC
import json
from copy import deepcopy
from typing import Any

from homeassistant.helpers.update_coordinator import ( CoordinatorEntity, DataUpdateCoordinator, UpdateFailed )
from homeassistant.components.device_tracker import ( SourceType, TrackerEntity )
from homeassistant.components.sensor import RestoreSensor
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.text import TextEntity
from homeassistant.components.time import TimeEntity
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.const import ( STATE_UNAVAILABLE, STATE_UNKNOWN, STATE_ON, STATE_OFF)
from homeassistant.exceptions import ( ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError )
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import device_registry as dr

from .mqtt_event import event_content
from .utils import ( time_from_pt_string, get_datetime, date_from_pt_string, time_from_string, parse_timestamp, rate_limit, log_call, parse_vehicle_rights, vehicle_removed_issue_id, SENSITIVE_DATA_FILTER, preconditioning_program_time )
from .exceptions import CommunicationError, RateLimitException

from .const import (
    DOMAIN,
    SUPPORTED_FEATURES_RETRY_DELAYS,
    FIELD_MOBILE_APP,
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID,
    UPDATE_INTERVAL,
    EMPTY_STATUS_LIMIT,
    COMMAND_HISTORY_LIMIT,
    COMMAND_STATUS_STILL_IN_PROGRESS,
    PENDING_ACTION_TIMEOUT,
    KWH_CORRECTION,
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
    ACTIVITY_RESULT_KEEP,
    ACTIVITY_STEPS_WINDOW,
    ACTIVITY_STEPS_MAX
)

_LOGGER = logging.getLogger(__name__)
# Attached once, at import: the coordinator used to addFilter() a fresh
# instance on every init (one per vehicle, on every setup and reload), and
# nothing ever removed the old one, so filters stacked on this logger
# (issue #414, PR #593).
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)

# Event fields overlaid onto the REST data, grouped by the REST section they
# update. Freshness is tracked per group (see _track_mqtt_changes), so every
# field _overlay_mqtt_state writes must be covered here.
_MQTT_OVERLAY_GROUPS = {
    "charging": lambda event: ((event.get("charging") or {}).get("hmi_state_code"), (event.get("charging") or {}).get("plugged")),
    "doors": lambda event: (event.get("doors") or {}).get("locking_state_code"),
    "preconditioning": lambda event: (event.get("preconditioning") or {}).get("status_code"),
    "door_opening": lambda event: (event.get("doors") or {}).get("open"),
}


class StellantisVehicleCoordinator(DataUpdateCoordinator):
    def __init__(self, hass:HomeAssistant, config, vehicle, stellantis, translations, config_entry) -> None:
        super().__init__(hass, _LOGGER, config_entry=config_entry, name = DOMAIN, update_interval=timedelta(seconds=UPDATE_INTERVAL))

        self._hass = hass
        self._translations = translations
        self._config = config
        self._vehicle = vehicle
        self._stellantis = stellantis
        self._sensors = {}
        # Last accepted MQTT vehicle event (see apply_mqtt_event) and the
        # ordering/freshness state that goes with it.
        self._mqtt_state = {}
        self._mqtt_last_key = None
        self._mqtt_changed_at:dict[str, datetime | None] = {}
        self._commands_history = {}
        self._disabled_commands = []
        # action_id of the command currently blocking further remote
        # commands, or None while none is blocking. Set as soon as that
        # command is sent and cleared once it reaches a final status.
        self._pending_action_id: str | None = None
        self._last_trip = None
#        self._total_trip = None
        self._manage_charge_limit_sent = False
        self._phase_offset = 0
        self._privacy_full_logged = False
        self._empty_status_count = 0
        self._vehicle_removed = False
        # Set once the maintenance endpoint has returned an empty result, so it
        # is not polled again for the lifetime of this coordinator (issue #623:
        # some vehicles 404 on every request and flooded the logs).
        self._maintenance_unsupported = False
        # Remote services the vehicle's subscription covers, keyed by "fds"
        # code; None until async_lookup_supported_features has succeeded.
        self._supported_features: dict[str, dict[str, Any]] | None = None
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

    @property
    def supported_features(self) -> dict[str, dict[str, Any]] | None:
        """ Remote services the vehicle's subscription covers, keyed by "fds" code.

        None means unknown (lookup pending or failed), {} means no services; a
        caller gating on this must treat None as "allowed".
        """
        return self._supported_features

    @log_call
    async def async_lookup_supported_features(self) -> None:
        """ Look up the remote services the vehicle's subscription covers.

        Only shown in the diagnostics for now, nothing depends on it yet, so a
        failure is logged and otherwise ignored. Communication errors are
        retried with a growing delay; an auth failure is not, as it is not
        raised inside setup or an update and so cannot start a reauth flow.
        """
        for delay in (*SUPPORTED_FEATURES_RETRY_DELAYS, None):
            try:
                response = await self._stellantis.get_vehicle_rights(self._vehicle)
            except ConfigEntryAuthFailed as err:
                _LOGGER.warning("Could not look up the vehicle's supported features: %s", err)
                return
            except (CommunicationError, RateLimitException) as err:
                if delay is None:
                    _LOGGER.warning("Could not look up the vehicle's supported features: %s", err)
                    return
                _LOGGER.debug("Supported features lookup failed, retrying in %s s: %s", delay, err)
                await asyncio.sleep(delay)
            else:
                self._supported_features = parse_vehicle_rights(response)
                _LOGGER.debug("Supported features: %s", self._supported_features)
                return

    @log_call
    async def _async_update_data(self) -> dict[str, Any] | None:
        """ Update vehicle data from Stellantis. """
        _LOGGER.debug("Coordinator config: %s", self._config)
        self._apply_refresh_interval_override()
        self._check_unconfirmed_commands()

        new_data = await self._fetch_new_data()
        if not new_data:
            return await self._handle_empty_status()

        self._empty_status_count = 0
        self._clear_vehicle_removed()
        self._log_privacy_mode(new_data.get("privacy", {}).get("state"))

        if self._is_stale(new_data):
            return self.data

        if self._mqtt_state:
            self._overlay_mqtt_state(new_data)

        await self.after_async_update_data(new_data)
        return new_data

    def _apply_refresh_interval_override(self) -> None:
        """ Consume the startup stagger and apply a user-configured refresh interval, if any. """
        if self._phase_offset:
            # The one-time startup stagger has been consumed, go back to the
            # normal cadence (a number_refresh_interval override, if any, is
            # re-applied just below).
            self._phase_offset = 0
            self.update_interval = timedelta(seconds=UPDATE_INTERVAL)

        refresh_interval = self._sensors.get("number_refresh_interval")
        if refresh_interval and refresh_interval > 0 and refresh_interval != self.update_interval.total_seconds():
            self.update_interval = timedelta(seconds=refresh_interval)

    async def _fetch_new_data(self) -> dict[str, Any] | None:
        """ Fetch the vehicle status and maintenance info, translating API errors. """
        try:
            new_data = await self._stellantis.get_vehicle_status(self._vehicle)
            if new_data:
                maintenance = {} if self._maintenance_unsupported else await self._stellantis.get_vehicle_maintenance(self._vehicle)
                if maintenance:
                    new_data["maintenance"] = {
                        "mileageBeforeMaintenance": maintenance.get("mileageBeforeMaintenance"),
                        "daysBeforeMaintenance": maintenance.get("daysBeforeMaintenance"),
                        "updatedAt": maintenance.get("updatedAt")
                    }
                elif not self._maintenance_unsupported:
                    _LOGGER.debug("Vehicle maintenance data not found - disabling further maintenance polling")
                    self._maintenance_unsupported = True
            return new_data
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            _LOGGER.debug("Error communicating with Stellantis API: %s", err)
            raise UpdateFailed(
                "Error communicating with Stellantis API, enable debug logging for details"
            ) from err

    async def _handle_empty_status(self) -> dict[str, Any] | None:
        """ Handle an empty status response: tolerate a short gap, fail on a sustained outage. """
        # Keep the last known data instead of blanking every entity on a
        # single empty response (404 / empty body).
        self._empty_status_count += 1
        _LOGGER.debug(
            "Empty vehicle status response (%s in a row), keeping last known data",
            self._empty_status_count,
        )

        if self._empty_status_count < EMPTY_STATUS_LIMIT:
            # Short gap: keep the last known data. ``self.data`` is still None
            # if this is the very first refresh, so fall back to an empty
            # dict - coordinator.data must never be None once entities exist,
            # several of them subscript it directly.
            return self.data or {}

        if self._empty_status_count % EMPTY_STATUS_LIMIT == 0 and not self._vehicle_removed:
            # Periodically check whether the vehicle was unpaired.
            await self._reconcile_vehicle()

        # Sustained outage: surface it so entities go unavailable.
        raise UpdateFailed("Empty vehicle status response")

    def _is_stale(self, new_data:dict[str, Any]) -> bool:
        """ Whether new_data's updatedAt is not newer than the currently held data. """
        if "updatedAt" not in new_data or not self.data or "updatedAt" not in self.data:
            return False
        current_dt = parse_timestamp(self.data["updatedAt"])
        new_dt = parse_timestamp(new_data["updatedAt"])
        if current_dt is None or new_dt is None:
            _LOGGER.debug("Invalid updatedAt values, proceeding with update without timestamp comparison")
            return False
        if new_dt <= current_dt:
            _LOGGER.debug("API did not return updated vehicle data, skipping sensor update")
            return True
        return False

    def stagger_first_poll(self, offset_seconds):
        """ Push this vehicle's next poll back once so several vehicles do not all
        poll at the same instant after a restart. """
        offset_seconds = int(offset_seconds)
        if offset_seconds <= 0:
            return
        self._phase_offset = offset_seconds
        self.update_interval = timedelta(seconds=UPDATE_INTERVAL + offset_seconds)

    def _log_privacy_mode(self, state):
        """ Log once when Stellantis private mode starts or stops pausing live data. """
        active = state == "Full"
        if active and not self._privacy_full_logged:
            self._privacy_full_logged = True
            _LOGGER.info("Private mode is enabled on vehicle %s, Stellantis has paused live data updates", self._vehicle["vin"])
        elif not active and self._privacy_full_logged:
            self._privacy_full_logged = False
            _LOGGER.info("Private mode is disabled on vehicle %s, live data updates resumed", self._vehicle["vin"])

    async def _reconcile_vehicle(self) -> None:
        """ Re-fetch the account vehicle list to check whether this vehicle was unpaired.

        Sets ``self._vehicle_removed`` and raises a repair issue only when the
        vehicle is confirmed gone from the account.
        """
        vin = self._vehicle["vin"]
        try:
            live = await self._stellantis.get_user_vehicles(force=True)
        except Exception as err:
            _LOGGER.debug("Could not refresh the vehicle list for %s: %s", vin, err)
            return
        live_vins = {vehicle.get("vin") for vehicle in live}
        if not live_vins or vin in live_vins:
            # List unavailable or the vehicle is still there: keep polling.
            return
        self._vehicle_removed = True
        _LOGGER.warning("Vehicle %s is no longer linked to this Stellantis account", vin)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            vehicle_removed_issue_id(vin),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="vehicle_removed",
            translation_placeholders={"vin": vin},
        )

    def _clear_vehicle_removed(self) -> None:
        """ Vehicle answered again: drop the repair issue and log the recovery once.

        The issue is persistent, so it can outlive the in-memory flag across a reload or restart.
        """
        ir.async_delete_issue(self._hass, DOMAIN, vehicle_removed_issue_id(self._vehicle["vin"]))
        if self._vehicle_removed:
            self._vehicle_removed = False
            _LOGGER.info("Vehicle %s is reachable again", self._vehicle["vin"])

    def get_translation(self, path, default = None):
        """ Get translation from path. """
        return self._translations.get(path, default)

    @property
    def vehicle_type(self):
        """ Vehicle type. """
        return self._vehicle["type"]

    @property
    def mqtt_state(self) -> dict[str, Any]:
        """ Last accepted MQTT vehicle event (see parse_mqtt_event), or {} before the first one. """
        return self._mqtt_state

    @callback
    def apply_mqtt_event(self, event:dict[str, Any]) -> None:
        """ Apply a parsed MQTT vehicle event (see parse_mqtt_event).

        Events for a given VIN are not guaranteed to arrive in order, so
        older ones are discarded first. Only the fields in
        _MQTT_OVERLAY_GROUPS reach the entities (see _overlay_mqtt_state);
        battery level and range stay REST-only, as the MQTT values lag
        behind REST and spike (checked against a month of both).
        """
        if not self._accept_mqtt_event_order(event):
            return

        if event_content(event) == event_content(self._mqtt_state):
            # Nothing actually changed (a duplicate) - don't wake entities for it.
            return

        self._track_mqtt_changes(event)
        self._mqtt_state = event
        if self.data:
            data = deepcopy(self.data)
            self._overlay_mqtt_state(data)
            # Not async_set_updated_data(): that would reset the REST poll timer.
            self.data = data
        self.async_update_listeners()

    def _accept_mqtt_event_order(self, event:dict[str, Any]) -> bool:
        """ Reject an MQTT event older than the last one accepted for this vehicle.

        Ordering key is (timestamp, event_counter). event_counter resets to 1
        on a new session, but the newer timestamp already orders that
        correctly. Don't special-case counter 1: it is always the
        session-start snapshot (reason 0), which often arrives after the
        session's next events while still holding the older state. A missing
        or unparsable timestamp or a missing counter can't be placed in the
        sequence, so the event is accepted rather than silently dropped.
        """
        timestamp = parse_timestamp(event.get("timestamp"))
        counter = event.get("event_counter")
        if timestamp is None or counter is None:
            return True

        key = (timestamp, counter)
        if self._mqtt_last_key is not None and key < self._mqtt_last_key:
            _LOGGER.debug(
                "Discarding out-of-order MQTT event for %s (key %s < last accepted %s)",
                self._vehicle["vin"], key, self._mqtt_last_key,
            )
            return False

        self._mqtt_last_key = key
        return True

    def _track_mqtt_changes(self, event:dict[str, Any]) -> None:
        """ Record, per overlay group, when its values last changed via MQTT.

        Events repeat the last known values with a fresh timestamp (in real
        captures soc_batt stayed at a stale 58 for hours while REST already
        reported 53), so the event timestamp says nothing about how fresh a
        value is; only a change seen via MQTT does. The first event after
        startup has nothing to compare with, so its values are left to REST
        (None) until they change.
        """
        event_dt = parse_timestamp(event.get("timestamp"))
        for group, values in _MQTT_OVERLAY_GROUPS.items():
            if not self._mqtt_state:
                self._mqtt_changed_at[group] = None
            elif values(event) != values(self._mqtt_state):
                self._mqtt_changed_at[group] = event_dt

    def _overlay_mqtt_state(self, data:dict[str, Any]) -> None:
        """ Write the fields of the last accepted MQTT event into REST-shaped ``data``, in place.

        Entities keep reading ``coordinator.data`` via their value_map, so the
        event is translated into the REST vocabulary. Each group is only
        overwritten if it last changed via MQTT after that section's REST
        timestamp, so a later REST poll wins again. Fields without a
        confirmed mapping are left to REST.
        """
        event = self._mqtt_state

        electric = next((energy for energy in data.get("energies") or [] if energy.get("type") == "Electric"), None)
        if electric is not None and self._mqtt_is_newer("charging", electric.get("createdAt") or data.get("updatedAt")):
            event_charging = event.get("charging") or {}
            charging = electric.setdefault("extension", {}).setdefault("electric", {}).setdefault("charging", {})
            # hmi_state codes matched against REST status at the same
            # timestamp; REST reports plugged-but-idle as Disconnected too.
            # 2 and 4 (seen around charge start) are unmapped.
            charging_status = {0: "Disconnected", 1: "InProgress", 3: "Stopped"}.get(event_charging.get("hmi_state_code"))
            if charging_status:
                charging["status"] = charging_status
            if event_charging.get("plugged") is not None:
                charging["plugged"] = event_charging["plugged"]

        doors_state = data.get("doorsState")
        if doors_state is not None and self._mqtt_is_newer("doors", doors_state.get("createdAt") or data.get("updatedAt")):
            locking_code = (event.get("doors") or {}).get("locking_state_code")
            locked_states = doors_state.get("lockedStates") or []
            # Only touch lockedStates when the lock state actually differs, so
            # finer REST values (e.g. SuperLocked) survive. 0 and 7 are
            # transient mid-(un)lock steps and are ignored.
            if locking_code == 1 and "Unlocked" in locked_states:
                doors_state["lockedStates"] = ["Locked"]
            elif locking_code == 3 and "Unlocked" not in locked_states:
                doors_state["lockedStates"] = ["Unlocked"]

        if doors_state is not None and self._mqtt_is_newer("door_opening", doors_state.get("createdAt") or data.get("updatedAt")):
            door_open = (event.get("doors") or {}).get("open") or {}
            names = {"Driver": "driver", "Passenger": "passenger", "RearLeft": "rear_left", "RearRight": "rear_right", "Trunk": "trunk"}
            for opening in doors_state.get("opening") or []:
                name = names.get(opening.get("identifier"))
                if name in door_open:
                    opening["state"] = "Open" if door_open[name] else "Closed"

        # REST sends this section as "preconditioning", "preconditionning" or
        # both, depending on the vehicle; keep every copy consistent.
        for key in ("preconditioning", "preconditionning"):
            air_conditioning = (data.get(key) or {}).get("airConditioning")
            if air_conditioning is not None and self._mqtt_is_newer("preconditioning", air_conditioning.get("createdAt") or data.get("updatedAt")):
                status = {0: "Disabled", 1: "Enabled", 2: "Finished"}.get((event.get("preconditioning") or {}).get("status_code"))
                if status:
                    air_conditioning["status"] = status

    def _mqtt_is_newer(self, group:str, rest_timestamp:Any) -> bool:
        """ Whether the group's last MQTT change is newer than the REST timestamp (a missing one counts as older). """
        changed_at = self._mqtt_changed_at.get(group)
        if changed_at is None:
            return False
        rest_dt = parse_timestamp(rest_timestamp)
        return rest_dt is None or changed_at > rest_dt

    @property
    def command_history(self):
        """ Commands history. """
        if not self._commands_history:
            return {}
        history_items = []
        for action_id in self._commands_history:
            action_name = self._commands_history[action_id]["name"]
            action_updates = self._commands_history[action_id]["updates"]
            for update in action_updates:
                status = update["info"]
                translation_path = f"component.stellantis_vehicles.entity.sensor.command_status.state.{status}"
                status = self.get_translation(translation_path, status)
                history_items.append((update["date"], f"{action_name}: {status}"))
        history_items.sort(key=lambda x: x[0], reverse=True)
        return {
            item[0].strftime("%d/%m/%y %H:%M:%S:%f")[:-4]: item[1]
            for item in history_items
        }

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
            return (get_datetime() - pending_command["sent_at"]).total_seconds() < PENDING_ACTION_TIMEOUT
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

    def _prune_command_history(self):
        """ Drop the oldest command-history entries beyond COMMAND_HISTORY_LIMIT.

        Every sent command adds an entry that would otherwise never be
        removed, growing this dict (and the linear sort in command_history)
        for as long as the coordinator lives.
        """
        excess = len(self._commands_history) - COMMAND_HISTORY_LIMIT
        for _ in range(max(0, excess)):
            oldest_id = next(iter(self._commands_history))
            del self._commands_history[oldest_id]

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

    async def update_command_history(self, action_id: str, update: str | None = None, result_code: str | None = None) -> None:
        """ Update command history.

        result_code is the code as the platform sent it, before resp_data
        turned it into a failure reason; it decides whether the user is told.
        """
        if action_id not in self._commands_history:
            return
        if update:
            command = self._commands_history[action_id]
            command["updates"].append({"info": update, "date": get_datetime()})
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
            # Decided before the retry below is taken: a timeout that is about
            # to be resent has not failed yet.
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
            if update == "not_compatible":
                if name not in self._disabled_commands:
                    self._disabled_commands.append(name)
            elif will_resend:
                # The vehicle was asleep and the command went nowhere. The platform
                # already tried to wake it, so send the same command once more rather
                # than a wakeup of our own, which is rate limited and drains the
                # service battery.
                retry = command.pop("retry")
                command["resend_pending"] = True
                _LOGGER.warning("Command '%s' to vehicle '%s' timed out, sending it once more in %ss", name, self._vehicle["vin"], COMMAND_RETRY_DELAY)
                self._stellantis.do_async(self._resend_command(action_id, retry), COMMAND_RETRY_DELAY, wait=False)
            if update not in COMMAND_STATUS_STILL_IN_PROGRESS and self._pending_action_id == action_id:
                self._pending_action_id = None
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

    def _book_landed(self, command):
        """ Book a failed program write or clear as done, its programs being in the vehicle data. """
        command["landed"] = True
        command.pop("watch", None)
        command["updates"].append({"info": COMMAND_STATUS_LANDED, "date": get_datetime()})
        _LOGGER.info("Command '%s' to vehicle '%s' ended without Complete, but the vehicle reports its programs", command["name"], self._vehicle["vin"])
        self._dismiss_notification(self._command_notification_id(command["name"]))

    def _check_landed_commands(self, data):
        """ Book recent failed program writes whose programs the new vehicle data shows. """
        now = get_datetime()
        for command in list(self._commands_history.values()):
            if not isinstance(command, dict) or "sent_at" not in command or command.get("landed") or command.get("resent_as") or command.get("resend_pending"):
                continue
            if (now - command["sent_at"]).total_seconds() > COMMAND_LANDED_WINDOW:
                continue
            last = command["updates"][-1]["info"] if command["updates"] else None
            if last is None or last in COMMAND_STATUS_STILL_IN_PROGRESS or last in COMMAND_STATUS_SUCCESS or last == "not_compatible":
                continue
            if self._programs_landed(command, data):
                self._book_landed(command)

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
            if pending.get("service") == "/VehCharge/state":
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

    def update_command_history_rate_limit(self, name):
        current_datetime = get_datetime()
        self._commands_history.update({current_datetime.time(): {"name": name, "updates": [{"info": "rate_limit", "date": current_datetime}]}})
        self._prune_command_history()
        self.async_update_listeners()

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

    async def send_command(self, name: str, service: str, message: dict[str, Any], retry_on_timeout: bool = False, internal: bool = False) -> str:
        """ Send a command to the vehicle and return its action id.

        With retry_on_timeout the command is kept so it can be sent once more if
        the vehicle was asleep. Only use it for commands that set state and can
        therefore be sent twice without doing something twice.

        internal marks a command the integration sent by itself and retries by
        itself, so its failures are not notified one by one.
        """
        if self.pending_action:
            pending_name = self._commands_history[self._pending_action_id]["name"]
            if not internal:
                # Otherwise a refused press leaves no trace but a toast, and
                # nothing at all when a script or automation pressed it.
                self._add_history_note(name, COMMAND_STATUS_REFUSED_PENDING)
            raise ServiceValidationError(
                translation_domain = DOMAIN,
                translation_key = "command_already_pending",
                translation_placeholders = {"name": name, "pending_name": pending_name}
            )
        try:
            action_id = await self._stellantis.send_mqtt_message(service, message, self._vehicle)
        except ConfigEntryAuthFailed as e:
            _LOGGER.warning("Authentication failed while sending command '%s' to vehicle '%s': %s", name, self._vehicle['vin'], str(e))
            self.config_entry.async_start_reauth(self.hass)
            action_id = None
        except Exception as e:
            _LOGGER.error("Failed to send command %s: %s", name, str(e))
            raise
        if action_id is None:
            _LOGGER.error("Failed to send command %s: it was not sent to the vehicle", name)
            raise HomeAssistantError(
                translation_domain = DOMAIN,
                translation_key = "command_not_sent",
                translation_placeholders = {"name": name}
            )
        # service/message are kept so a 400 "invalid token" response for
        # this action_id can be retried with its own payload instead of
        # whatever command was sent last account-wide (see _on_mqtt_message).
        # sent_at is the fallback pending_action uses before any update
        # has arrived yet (see pending_action).
        command = {"name": name, "updates": [], "service": service, "message": message, "retried": False, "sent_at": get_datetime()}
        if internal:
            command["internal"] = True
        if retry_on_timeout:
            command["retry"] = {"service": service, "message": deepcopy(message), "sent_while_running": self.preconditioning_is_running}
        self._commands_history.update({action_id: command})
        self._prune_command_history()
        self._pending_action_id = action_id
        self.async_update_listeners()
        return action_id

    @rate_limit(6, 1200) # 6 per 20 min
    async def send_wakeup_command(self, button_name, internal = False):
        """ Send wakeup command to the vehicle. """
        return await self.send_command(button_name, "/VehCharge/state", {"action": "state"}, internal = internal)

    async def send_doors_command(self, button_name, action):
        """ Send doors command to the vehicle. """
        await self.send_command(button_name, "/Doors", {"action": action})

    async def send_horn_command(self, button_name):
        """ Send horn command to the vehicle. """
        await self.send_command(button_name, "/Horn", {"nb_horn": "2", "action": "activate"})

    async def send_lights_command(self, button_name):
        """ Send lights command to the vehicle. """
        await self.send_command(button_name, "/Lights", {"duration": "10", "action": "activate"})

    async def send_charge_command(self, button_name, update_only_time = False, action = "immediate"):
        """ Send charge command to the vehicle. """
        current_hour = self._sensors.get("time_battery_charging_start")
        if update_only_time:
            current_status = self._sensors.get("battery_charging")
            if current_status != "InProgress":
                    action = "delayed"
        await self.send_command(button_name, "/VehCharge", {"program": {"hour": current_hour.hour, "minute": current_hour.minute}, "type": action})

    async def send_charge_limit_command(self, button_name, action):
        """ Send charge limit command to the vehicle. """
        await self.send_command(button_name, "/VehCharge/limit", {"action": action})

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

    def _vehicle_asleep(self):
        """ Whether the vehicle data is so old that the vehicle is asleep.

        Unknown data age counts as awake: no wakeup on a guess.
        """
        if self._woken_at is not None and (get_datetime() - self._woken_at).total_seconds() < PRECONDITIONING_WAKEUP_DATA_AGE:
            return False
        times = [parse_timestamp((self.data or {}).get("updatedAt")), parse_timestamp((self._mqtt_state or {}).get("timestamp"))]
        times = [t for t in times if t is not None]
        if not times:
            return False
        return (get_datetime() - max(times)).total_seconds() > PRECONDITIONING_WAKEUP_DATA_AGE

    async def _wake_before_queue(self):
        """ Wake the vehicle ahead of the queue; True once it is awake or cannot be woken by us.

        Called when nothing is in flight. One WakeUp at a time, up to
        PRECONDITIONING_WAKEUP_ATTEMPTS in a row, stopping at the first that
        completes. When all of them fail the queue is dropped and the user is
        told once. A rate limited WakeUp leaves the waking to the platform.
        """
        if self._wakeup is not None:
            command = self._commands_history.get(self._wakeup["action_id"])
            last = command["updates"][-1]["info"] if command and command["updates"] else None
            if last in COMMAND_STATUS_SUCCESS:
                self._wakeup = None
                self._woken_at = get_datetime()
                self._dismiss_notification(self._command_notification_id("vehicle_unreachable"))
                self._unreachable_at = None
                return True
            if self._wakeup["attempts"] >= PRECONDITIONING_WAKEUP_ATTEMPTS:
                attempts = self._wakeup["attempts"]
                self._wakeup = None
                names = [queued["name"] for queued in self._command_queue]
                _LOGGER.warning("Vehicle '%s' did not wake up after %s attempts, not sent: %s", self._vehicle["vin"], attempts, ", ".join(names))
                for name in names:
                    self._add_history_note(name, COMMAND_STATUS_QUEUE_DROPPED)
                self._command_queue = []
                self._unreachable_at = get_datetime()
                self.async_update_listeners()
                details = f"{self._vehicle_display_name()}: {', '.join(names)} ({attempts}x WakeUp: {self.get_translation(f'component.stellantis_vehicles.entity.sensor.command_status.state.{last}', last)})"
                self._stellantis.do_async(self._stellantis.hass_notify("vehicle_unreachable", self._command_notification_id("vehicle_unreachable"), details), wait=False)
                return False
        elif not self._vehicle_asleep():
            return True
        attempts = self._wakeup["attempts"] + 1 if self._wakeup else 1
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
        self._wakeup = {"attempts": attempts, "action_id": action_id}
        self.async_update_listeners()
        if action_id is None and attempts < PRECONDITIONING_WAKEUP_ATTEMPTS:
            return await self._wake_before_queue()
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

    async def _send_queued_commands(self):
        """ Send the next queued command if nothing is in flight, drop those that waited too long. """
        now = get_datetime()
        expired = [queued for queued in self._command_queue if (now - queued["queued_at"]).total_seconds() > PRECONDITIONING_QUEUE_MAX_WAIT]
        for queued in expired:
            self._command_queue.remove(queued)
            _LOGGER.warning("Command '%s' to vehicle '%s' waited %s minutes for the command before it and was not sent", queued["name"], self._vehicle["vin"], PRECONDITIONING_QUEUE_MAX_WAIT // 60)
            self._add_history_note(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
            self._notify_command_failed(queued["name"], COMMAND_STATUS_QUEUE_DROPPED)
        if not self._command_queue or self._command_in_flight():
            return
        if not await self._wake_before_queue():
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

    async def send_abrp_data(self, new_data: dict[str, Any]) -> None:
        """ Send vehicle data to ABRP. """
        last_position = new_data.get("lastPosition")
        if not isinstance(last_position, dict):
            last_position = {}
        coordinates = last_position.get("geometry", {}).get("coordinates") or []
        heading = last_position.get("properties", {}).get("heading")

        tlm = {
            "utc": int(get_datetime().astimezone(UTC).timestamp()),
            "soc": None,
            "power": None,
            "speed": None,
            "lat": None,
            "lon": None,
            "is_charging": False,
            "is_dcfc": False,
            "is_parked": False
        }

        if self._sensors.get("battery") is not None:
            tlm["soc"] = self._sensors.get("battery")
        if self._sensors.get("speed") is not None:
            tlm["speed"] = self._sensors.get("speed")
        if len(coordinates) >= 2:
            tlm["lat"] = float(coordinates[1])
            tlm["lon"] = float(coordinates[0])
        if self._sensors.get("battery_charging") is not None:
            tlm["is_charging"] = self._sensors.get("battery_charging") == "InProgress"
        if self._sensors.get("battery_charging_type") is not None:
            tlm["is_dcfc"] = tlm["is_charging"] and self._sensors.get("battery_charging_type") == "Quick"
        if self._sensors.get("engine") is not None:
            tlm["is_parked"] = self._sensors.get("engine") == "Stop"
        if self._sensors.get("battery_health_resistance") is not None:
            tlm["soh"] = float(self._sensors.get("battery_health_resistance"))
        if self._sensors.get("battery_health_capacity") is not None:
            tlm["soh"] = float(self._sensors.get("battery_health_capacity"))
        if heading is not None:
            tlm["heading"] = float(heading)
        if len(coordinates) == 3:
            tlm["elevation"] = float(coordinates[2])
        if self._sensors.get("temperature") is not None:
            tlm["ext_temp"] = self._sensors.get("temperature")
        if self._sensors.get("mileage") is not None:
            tlm["odometer"] = self._sensors.get("mileage")
        if self._sensors.get("autonomy") is not None:
            tlm["est_battery_range"] = self._sensors.get("autonomy")

        params = {"tlm": json.dumps(tlm), "token": self._sensors.get("text_abrp_token")}
        await self._stellantis.send_abrp_data(params)


    async def after_async_update_data(self, new_data: dict[str, Any]) -> None:
        """ Apply changes and do actions after vehicle data update.

        ``new_data`` is passed explicitly (here and in the methods called from
        here) because ``self.data`` is not updated by the framework until this
        whole update cycle returns. ``self._sensors``, kept up to date
        independently by the entities, is read the normal way via ``self``.
        """
        self._check_landed_commands(new_data)
        if self.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            await self._auto_stop_charge_at_limit()
            await self._sync_abrp_if_enabled(new_data)
            # Before the automatic clear, which leaves the vehicle alone
            # while anything is queued or in flight.
            if self._command_queue:
                await self._send_queued_commands()
            await self._auto_clear_preconditioning_programs(new_data)
        await self._fetch_last_trip_on_engine_stop(new_data)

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

    async def _auto_stop_charge_at_limit(self) -> None:
        """ Send a delayed charge-stop command once the configured limit is reached. """
        if "battery_charging" not in self._sensors:
            return
        if self._sensors.get("battery_charging_limit") == "Partial":
            return
        if self._sensors.get("battery_charging") != "InProgress":
            self._manage_charge_limit_sent = False
            return
        if self._manage_charge_limit_sent:
            return
        charge_limit_on = self._sensors.get("switch_battery_charging_limit", False)
        charge_limit = self._sensors.get("number_battery_charging_limit")
        battery = self._sensors.get("battery")
        if not (charge_limit_on and charge_limit and battery is not None):
            return
        if int(float(battery)) < int(charge_limit):
            return
        # The stop command carries the charging start time (hour/minute); until
        # the vehicle reports one this is a normal state, not an error.
        if self._sensors.get("time_battery_charging_start") is None:
            _LOGGER.debug("Cannot auto-stop charging for vehicle %s yet: no charging start time known", self._vehicle["vin"])
            return
        button_name = self.get_translation("component.stellantis_vehicles.entity.button.charge_stop.name")
        try:
            await self.send_charge_command(button_name, False, "delayed")
        except (HomeAssistantError, CommunicationError) as err:
            # Raising here would fail the whole update and discard the fresh data.
            _LOGGER.warning("Could not stop charging vehicle %s at the configured limit, retrying on the next update: %s", self._vehicle["vin"], err)
            return
        self._manage_charge_limit_sent = True

    async def _sync_abrp_if_enabled(self, new_data: dict[str, Any]) -> None:
        """ Push the current status to ABRP if sync is enabled with a valid token. """
        if not self._sensors.get("switch_abrp_sync"):
            return
        token = self._sensors.get("text_abrp_token")
        if not token or len(token) != 36:
            return
        await self.send_abrp_data(new_data)

    async def _fetch_last_trip_on_engine_stop(self, new_data: dict[str, Any]) -> None:
        """ Fetch the last trip once the engine transitions from running to Stop. """
        current_engine_status = self._sensors.get("engine")
        new_engine_status = new_data.get("ignition", {}).get("type")
        if new_engine_status != "Stop":
            return
        if current_engine_status in (None, "Stop"):
            _LOGGER.debug("No last-trip fetch needed (engine %s -> Stop)", current_engine_status)
            return
        _LOGGER.debug("Engine status changed from %s to %s, fetching last trip data", current_engine_status, new_engine_status)
        await self.get_vehicle_last_trip()

    async def get_vehicle_last_trip(self):
        """ Get last trip from Stellantis. """
        try:
            trips = await self._stellantis.get_vehicle_last_trip(self._vehicle)
            if "_embedded" in trips and "trips" in trips["_embedded"] and trips["_embedded"]["trips"]:
                if not self._last_trip or self._last_trip["id"] != trips["_embedded"]["trips"][-1]["id"]:
                    self._last_trip = trips["_embedded"]["trips"][-1]
        except Exception as e:
            _LOGGER.warning("Failed to fetch last trip data: %s", e)

#     def parse_trips_page_data(self, data):
#         result = []
#         if "_embedded" in data and "trips" in data["_embedded"] and data["_embedded"]["trips"]:
#             for trip in data["_embedded"]["trips"]:
#                 item = {"engine": {}}
#                 if "startMileage" in trip:
#                     item["start_mileage"] = float(trip["startMileage"])
#                 if "energyConsumptions" in trip:
#                     for consuption in trip["energyConsumptions"]:
#                         if not "type" in consuption or not "consumption" in consuption or not "avgConsumption" in consuption:
#                             _LOGGER.error(consuption)
#                             continue
#                         trip_consumption = float(consuption["consumption"]) / 1000
#                         trip_avg_consumption = float(consuption["avgConsumption"]) / 1000
#                         if trip_consumption <= 0 or trip_avg_consumption <= 0:
#                             _LOGGER.error(consuption)
#                             continue
#                         trip_distance = trip_consumption / (trip_avg_consumption / 100)
#                         item["engine"][consuption["type"].lower()] = {
#                             "distance": trip_distance,
#                             "consumption": trip_consumption
#                         }
#                 else:
#                     continue
#                 if not item["engine"]:
#                     continue
#                 result.append(item)
#         return result
#
#     async def get_vehicle_trips(self):
#         vehicle_trips_request = await self._stellantis.get_vehicle_trips()
#         total_trips = int(vehicle_trips_request["total"])
#         next_page_url = vehicle_trips_request["_links"]["next"]["href"]
#         pages = math.ceil(total_trips / 60) - 1
#         result = self.parse_trips_page_data(vehicle_trips_request)
#         if pages > 1:
#             for _ in range(pages):
#                 page_token = next_page_url.split("pageToken=")[1]
#                 page_trips_request = await self._stellantis.get_vehicle_trips(page_token)
#                 result = result + self.parse_trips_page_data(page_trips_request)
#                 if "next" in page_trips_request["_links"]:
#                     next_page_url = page_trips_request["_links"]["next"]["href"]
#         self._total_trip = {"totals": total_trips, "trips": result}

class StellantisBaseEntity(CoordinatorEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator)

        self._coordinator: StellantisVehicleCoordinator = coordinator
        self._hass = self._coordinator._hass
        self._config = self._coordinator._config
        self._vehicle = self._coordinator._vehicle
        self._stellantis = self._coordinator._stellantis
        self._data = {}

        self._key = description.key

        key_formatted = re.sub(r'(?<!^)(?=[A-Z])', '_', self._key).lower()

        self.entity_description     = description
        self._attr_translation_key  = description.translation_key
        self._attr_has_entity_name  = True
        self._attr_unique_id        = self._vehicle["vin"] + "_" + key_formatted
        self._attr_extra_state_attributes = {}
        self._attr_suggested_unit_of_measurement = None
        self._attr_available = True

        if hasattr(description, "unit_of_measurement"):
            self._attr_native_unit_of_measurement = description.unit_of_measurement

        if hasattr(description, "device_class"):
            self._attr_device_class = description.device_class

        if hasattr(description, "state_class"):
            self._attr_state_class = description.state_class

        if hasattr(description, "entity_category"):
            self._attr_entity_category = description.entity_category

    @property
    def device_info(self):
        """ Core device info. """
        return {
            "identifiers": {
                (DOMAIN, self._vehicle["vin"], self._vehicle["type"])
            },
            "name": self._vehicle["vin"],
            "model": self._coordinator.get_translation(f"component.stellantis_vehicles.entity.sensor.type.state.{self._vehicle["type"].lower()}", self._vehicle["type"]) + " - " + self._vehicle["vin"],
            "manufacturer": self._vehicle.get("brand") or self._config[FIELD_MOBILE_APP]
        }

    def value_was_updated(self):
        """ Check if value was changed. """
        current_value = self._coordinator._sensors.get(self._key)
        self.get_value(self._value_map)
        new_value = self._coordinator._sensors.get(self._key)
        return current_value != new_value

    def get_updated_at_from_map(self, updated_at_map):
        """ Get data updated_at from map. """
        return self.get_value_from_map(updated_at_map)

    def get_value_from_map(self, value_map):
        """ Get data value from map. """
        vehicle_data = self._coordinator.data
        value = None
        for key in value_map:
            if value is None: # first key in the map
                if key in vehicle_data:
                    value = vehicle_data[key]
            else: # following keys in the map (value has been set with result of previous key)
                if isinstance(key, dict):
                    if isinstance(value, list): # key is a dict and value a list
                        # Use dictionnary in map as key_field, key_value to look for in value list
                        key_field, key_value = next(iter(key.items()))
                        # Select value in list with key_field matching to key_value
                        value = next((item for item in value if item.get(key_field) == key_value), None)
                    else: # set value to None if key is dictionnary and value not a list
                        value = None
                elif isinstance(key, int) or key in value:
                    value = value[key]
                else: # value not an array and key not found in value
                    value = None
            if value is None: # Stop iteration immediately if None value encountered at this stage
                break

        return value

    def get_value(self, value_map):
        """ Get entity value and convert to HASS style. """
        key = self._key
        if hasattr(self, '_sensor_key'):
            key = self._sensor_key

        value = self.get_value_from_map(value_map)

        if key == "mileage":
            if (not value or float(value) == 0) and self._coordinator._sensors.get('mileage') and float(self._coordinator._sensors.get('mileage')) > 0:
                value = self._coordinator._sensors.get('mileage')

        if value is not None or key not in self._coordinator._sensors:
            self._coordinator._sensors[key] = value

        if value is None:
            return None

        if key == "fuel_consumption_total":
            value = float(value)/100

        if key in ["time_battery_charging_start", "battery_charging_end"]:
            if key == "time_battery_charging_start":
                value = time_from_pt_string(value)
                self._coordinator._sensors[key] = value
            if key == "battery_charging_end":
                new_updated_at = get_datetime()
                value = date_from_pt_string(value, new_updated_at)
                charge_limit_on = self._coordinator._sensors.get("switch_battery_charging_limit", False)
                charge_limit = self._coordinator._sensors.get("number_battery_charging_limit")
                current_battery = self._coordinator._sensors.get("battery")
                if charge_limit_on and charge_limit and int(float(current_battery)) < 100:
                    now_timestamp = datetime.timestamp(new_updated_at)
                    value_timestamp = datetime.timestamp(value)
                    diff = value_timestamp - now_timestamp
                    limit_diff = (diff / (100 - int(float(current_battery)))) * (int(charge_limit) - int(float(current_battery)))
                    value = get_datetime(datetime.fromtimestamp((now_timestamp + limit_diff)))

        if key in ["battery_capacity", "battery_residual"]:
            if int(value) < 1:
                value = None
            else:
                value = float(value) / 1000

            # https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/issues/272
            correction_on = self._coordinator._sensors.get("switch_battery_values_correction", False)
            if value and correction_on:
                value = value * KWH_CORRECTION

        if key in ["coolant_temperature", "oil_temperature", "air_temperature"]:
            value = float(value)

            # Convert to Celsius if reported in Fahrenheit
            country = self._coordinator._config.get("country_code", "").upper()
            fahrenheit_countries = {"US", "BS", "BZ", "KY", "PW", "FM", "MH", "GU", "MP", "AS", "VI", "LR", "MM", "GB"}  # Adjust this list if needed

            if country in fahrenheit_countries:
                value = (value - 32) * 5.0 / 9.0

        if key == 'battery':
            value = int(value)
            # Read the autonomy from the current payload rather than from the
            # retained sensor cache: the cache keeps the previous value when the
            # field is absent (sleeping car), so a stale 0 would zero a fresh
            # battery level and freeze the sensor.
            autonomy = self.get_value_from_map(["energies", {"type": "Electric"}, "autonomy"])
            if value > 90 and autonomy is not None and autonomy == 0:
                # https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/pull/476
                value = 0

        if isinstance(value, str):
            value = value.lower()

        return value

    @property
    def available_command(self):
        """ Base availability property for mqtt commands. """
        mqtt_is_connected = self._stellantis and self._stellantis._mqtt and self._stellantis._mqtt.is_connected() and self._stellantis._mqtt_connected
        command_is_enabled = self.name not in self._coordinator._disabled_commands
        return mqtt_is_connected and command_is_enabled

    @callback
    def _handle_coordinator_update(self):
        """ Coordinator handler. """
        self.coordinator_update()
        self.async_write_ha_state()

    def coordinator_update(self):
        """ Actions on coordinator update. """
        raise NotImplementedError


class StellantisBaseDevice(StellantisBaseEntity, TrackerEntity):
    @property
    def entity_picture(self):
        """ Entity picture. """
        if "picture" in self._coordinator._vehicle:
            return str(self._coordinator._vehicle["picture"])
        return None

    @property
    def force_update(self):
        """ Force update. """
        return False

    @property
    def _last_position(self):
        """ Last known position feature. """
        last_position = self._coordinator.data.get("lastPosition")
        return last_position if isinstance(last_position, dict) else {}

    @property
    def _coordinates(self):
        """ GPS coordinates [lon, lat, alt] of the last known position. """
        geometry = self._last_position.get("geometry") or {}
        coordinates = geometry.get("coordinates")
        return coordinates if isinstance(coordinates, list) else []

    @property
    def _position_properties(self):
        """ Properties of the last known position. """
        properties = self._last_position.get("properties")
        return properties if isinstance(properties, dict) else {}

    @property
    def latitude(self):
        """ Latitude. """
        return float(self._coordinates[1]) if len(self._coordinates) >= 2 else None

    @property
    def longitude(self):
        """ Longitude. """
        return float(self._coordinates[0]) if len(self._coordinates) >= 2 else None

    @property
    def location_accuracy(self):
        """ Location accuracy. """
        return 10 if len(self._coordinates) >= 2 else None

    @property
    def source_type(self):
        """ Source type. """
        return SourceType.GPS

    @property
    def extra_state_attributes(self):
        """ Extra state attributes. """
        attributes = dict(self._attr_extra_state_attributes)
        coordinates = self._coordinates
        properties = self._position_properties
        attributes["altitude"] = float(coordinates[2]) if len(coordinates) == 3 else None
        attributes["fix_status"] = properties.get("fixStatus")
        attributes["signal_quality"] = properties.get("signalQuality")
        attributes["position_updated_at"] = properties.get("createdAt")
        return attributes

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisRestoreSensor(StellantisBaseEntity, RestoreSensor):
    async def async_added_to_hass(self):
        """Restore entity data on system restart."""
        await super().async_added_to_hass()

        # Preferred path: restore native sensor data (avoids unit conversion issues)
        sensor_data = await self.async_get_last_sensor_data()
        restored_state = None
        value = None

        if sensor_data is not None and sensor_data.native_value is not None:
            value = sensor_data.native_value
            # If a native unit was stored, ensure our entity reflects it
            if getattr(sensor_data, "native_unit_of_measurement", None):
                self._attr_native_unit_of_measurement = sensor_data.native_unit_of_measurement
        else:
            # Fallback for older stored states (or first run)
            restored_state = await self.async_get_last_state()
            if restored_state and restored_state.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                value = restored_state.state
                if self._key == "battery_charging_end":
                    value = datetime.fromisoformat(value)

        if value is not None:
            self._attr_native_value = value
            self._coordinator._sensors[self._key] = value

        if self._key not in ["command_status"]: # TODO: remove this check on future release, need to remove dummy attributes
            # Restore attributes from the last state record (if present)
            if restored_state is None:
                restored_state = await self.async_get_last_state()
            if restored_state:
                for key, attr_val in restored_state.attributes.items():
                    # TODO: remove this check on future release, need to rename the attribute
                    if key in ["updated_at", "Updated at", "Aggiornato al"]:
                        key = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
                    self._attr_extra_state_attributes[key] = attr_val

        self.coordinator_update()

    def coordinator_update(self):
        """Coordinator update."""
        return True


class StellantisBaseSensor(StellantisRestoreSensor):
    def __init__(self, coordinator, description, value_map=None, updated_at_map=None, available=None) -> None:
        super().__init__(coordinator, description)

        if value_map is None:
            value_map = []
        if updated_at_map is None:
            updated_at_map = []

        self._value_map = deepcopy(value_map)
        self._updated_at_map = deepcopy(updated_at_map)

        self._available = available

    @property
    def available(self):
        """ Base availability rules. """
        result = True
        if not self._available:
            return result
        for rule in self._available:
            if not result:
                break
            for key in rule:
                if not result:
                    break
                if result and key in self._coordinator._sensors:
                    if isinstance(rule[key], list):
                        result = self._coordinator._sensors.get(key) in rule[key]
                    else:
                        result = rule[key] == self._coordinator._sensors.get(key)
        return result

    def coordinator_update(self):
        """ Coordinator update. """
        if self.value_was_updated():
            label = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
            self._attr_extra_state_attributes[label] = self.get_updated_at_from_map(self._updated_at_map)
            self._attr_native_value = self.get_value(self._value_map)


class StellantisBaseBinarySensor(StellantisBaseEntity, BinarySensorEntity):
    def __init__(self, coordinator, description, value_map=None, updated_at_map=None, on_value=None) -> None:
        super().__init__(coordinator, description)

        if value_map is None:
            value_map = []
        if updated_at_map is None:
            updated_at_map = []

        self._value_map = deepcopy(value_map)
        self._updated_at_map = deepcopy(updated_at_map)

        self._on_value = on_value

        self._attr_device_class = description.device_class

        self.coordinator_update()

    def coordinator_update(self):
        """ Coordinator update. """
        if self.value_was_updated():
            label = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
            self._attr_extra_state_attributes[label] = self.get_updated_at_from_map(self._updated_at_map)
            value = self.get_value(self._value_map)
            if value is None:
                return
            elif isinstance(value, list):
                self._attr_is_on = self._on_value in value
            else:
                self._attr_is_on = str(value).lower() == str(self._on_value).lower()


class StellantisBaseButton(StellantisBaseEntity, ButtonEntity):
    @property
    def available(self):
        """ Available. """
        return self.available_command

    async def async_press(self):
        """ Button press. """
        raise NotImplementedError

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisBaseActionButton(StellantisBaseButton):
    def __init__(self, coordinator, description, action) -> None:
        super().__init__(coordinator, description)
        self._action = action


class StellantisRestoreEntity(StellantisBaseEntity, RestoreEntity):
    async def async_added_to_hass(self):
        """ Restore entity data to HASS style on system restart. """
        await super().async_added_to_hass()
        restored_data = await self.async_get_last_state()
        if restored_data and restored_data.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
            value = restored_data.state
            if restored_data.state == STATE_ON:
                value = True
            elif restored_data.state == STATE_OFF:
                value = False
            elif self._sensor_key.startswith("number_"):
                value = float(value)
            elif self._sensor_key.startswith("time_"):
                value = time_from_string(value)
            self._coordinator._sensors[self._sensor_key] = value
        self.coordinator_update()

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisBaseNumber(StellantisRestoreEntity, NumberEntity):
    def __init__(self, coordinator, description, default_value = None) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"number_{self._key}"
        self._default_value = None
        if default_value:
            self._default_value = float(default_value)

    @property
    def native_value(self):
        """ Native value. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = float(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return self._default_value

    async def async_set_native_value(self, value:float) -> None:
        """ Set native value. """
        self._attr_native_value = value
        self._coordinator._sensors[self._sensor_key] = float(value)
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, float(value))
        await self._coordinator.async_request_refresh()


class StellantisBaseSwitch(StellantisRestoreEntity, SwitchEntity):
    def __init__(self, coordinator, description, default_value = False) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"switch_{self._key}"
        self._default_value = bool(default_value)

    @property
    def is_on(self):
        """ Is on. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = bool(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        self._coordinator._sensors[self._sensor_key] = self._default_value
        return self._default_value

    async def async_turn_on(self, **kwargs:Any) -> None:
        """ Turn on. """
        self._attr_is_on = True
        self._coordinator._sensors[self._sensor_key] = True
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, True)
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs:Any) -> None:
        """ Turn off. """
        self._attr_is_on = False
        self._coordinator._sensors[self._sensor_key] = False
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, False)
        await self._coordinator.async_request_refresh()


class StellantisBaseText(StellantisRestoreEntity, TextEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"text_{self._key}"

    @property
    def native_value(self):
        """ Native value. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = str(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return ""

    async def async_set_value(self, value:str) -> None:
        """ Set value. """
        self._attr_native_value = value
        self._coordinator._sensors[self._sensor_key] = str(value)
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, str(value))
        await self._coordinator.async_request_refresh()


class StellantisBaseTime(StellantisRestoreEntity, TimeEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"time_{self._key}"

    @property
    def native_value(self):
        """ Native value. """
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return None


class StellantisPreconditioningProgramEntity:
    """ Shared behaviour of the preconditioning program entities.

    Each entity owns one field of one program slot. The value is read back from
    the vehicle data, the entity keeps no local copy of the schedule.
    """
    def __init__(self, coordinator, description, slot) -> None:
        super().__init__(coordinator, description)
        self._slot = slot

    @property
    def available(self):
        """ Available. """
        return self.available_command

    @property
    def program(self):
        """ Current program of the slot owned by this entity. """
        return self._coordinator.get_programs()[f"program{self._slot}"]

    @property
    def has_program_data(self):
        """ True when the vehicle data contains the preconditioning programs. """
        return bool(self._coordinator.preconditioning_data)

    async def write_program(self, day, hour, minute, on):
        """ Write the slot owned by this entity to the vehicle. """
        await self._coordinator.send_preconditioning_program(self.name, self._slot, day, hour, minute, on)
        await self._coordinator.async_refresh()
