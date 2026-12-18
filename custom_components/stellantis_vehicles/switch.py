import logging

from homeassistant.core import HomeAssistant
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory

from .base import ( StellantisBaseEntity, StellantisBaseSwitch, StellantisPreconditioningProgramEntity )

from .const import (
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID,
    PRECONDITIONING_PROGRAM_SLOTS
)

_LOGGER = logging.getLogger(__name__)

# Serialize command calls so a bulk action can't flood the Stellantis cloud.
PARALLEL_UPDATES = 1

async def async_setup_entry(hass:HomeAssistant, entry, async_add_entities) -> None:
    stellantis = entry.runtime_data
    entities = []

    vehicles = await stellantis.get_user_vehicles()

    for vehicle in vehicles:
        coordinator = await stellantis.async_get_coordinator(vehicle)
        if coordinator.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            if stellantis.remote_commands:
                description = SwitchEntityDescription(
                    name = "battery_charging_limit",
                    key = "battery_charging_limit",
                    translation_key = "battery_charging_limit",
                    icon = "mdi:battery-charging-60",
                    entity_category = EntityCategory.CONFIG
                )
                entities.extend([StellantisBatteryChargingLimitSwitch(coordinator, description)])

                for slot in PRECONDITIONING_PROGRAM_SLOTS:
                    description = SwitchEntityDescription(
                        name = f"program{slot}_enabled",
                        key = f"program{slot}_enabled",
                        translation_key = f"program{slot}_enabled",
                        icon = "mdi:calendar-check"
                    )
                    entities.extend([StellantisPreconditioningProgramSwitch(coordinator, description, slot)])

                description = SwitchEntityDescription(
                    name = "clear_programs_automatically",
                    key = "clear_programs_automatically",
                    translation_key = "clear_programs_automatically",
                    icon = "mdi:calendar-remove-outline",
                    entity_category = EntityCategory.CONFIG
                )
                entities.extend([StellantisAutoClearSwitch(coordinator, description, True)])

            description = SwitchEntityDescription(
                name = "abrp_sync",
                key = "abrp_sync",
                translation_key = "abrp_sync",
                icon = "mdi:source-branch-sync",
                entity_category = EntityCategory.CONFIG
            )
            entities.extend([StellantisAbrpSyncSwitch(coordinator, description)])

            description = SwitchEntityDescription(
                name = "battery_values_correction",
                key = "battery_values_correction",
                translation_key = "battery_values_correction",
                icon = "mdi:auto-fix",
                entity_category = EntityCategory.CONFIG
            )
            entities.extend([StellantisBaseSwitch(coordinator, description)])

        # avgSpeed is in m/s on some vehicles and already in km/h on others:
        # the switch keeps the m/s conversion until the vehicle says otherwise.
        description = SwitchEntityDescription(
            name = "avg_speed_correction",
            key = "avg_speed_correction",
            translation_key = "avg_speed_correction",
            icon = "mdi:auto-fix",
            entity_category = EntityCategory.CONFIG
        )
        entities.extend([StellantisBaseSwitch(coordinator, description, default_on=True)])

        description = SwitchEntityDescription(
            name = "battery_preheating",
            key = "battery_preheating",
            translation_key = "battery_preheating",
            icon = "mdi:heat-wave"
        )
        if stellantis.remote_commands and coordinator.supports("switch", "battery_preheating"):
            entities.extend([StellantisBatteryPreheatingSwitch(coordinator, description)])

        description = SwitchEntityDescription(
            name = "battery_charging_schedule",
            key = "battery_charging_schedule",
            translation_key = "battery_charging_schedule",
            icon = "mdi:battery-clock"
        )
        if stellantis.remote_commands and coordinator.supports("switch", "battery_charging_schedule"):
            entities.extend([StellantisChargingScheduleSwitch(coordinator, description)])

    async_add_entities([entity for entity in entities if entity._coordinator.supports("switch", entity._key)])


class StellantisBatteryChargingLimitSwitch(StellantisBaseSwitch):
    @property
    def available(self):
        return super().available and self._coordinator._sensors.get("number_battery_charging_limit", False) and self._coordinator._sensors.get("battery_charging_limit", None) != "Partial"


class StellantisAbrpSyncSwitch(StellantisBaseSwitch):
    @property
    def available(self):
        return super().available and self._coordinator._sensors.get("text_abrp_token") and len(self._coordinator._sensors.get("text_abrp_token")) == 36


class StellantisAutoClearSwitch(StellantisBaseSwitch):
    @property
    def extra_state_attributes(self):
        """ Where the automatic clear stands: sending, waiting after a failure, or idle. """
        return {**self._attr_extra_state_attributes, **self._coordinator.auto_clear_state}


class StellantisPreconditioningProgramSwitch(StellantisPreconditioningProgramEntity, StellantisBaseSwitch):
    @property
    def extra_state_attributes(self):
        """ confirmed is false while the state shows a write or clear the vehicle has not reported yet. """
        return {**self._attr_extra_state_attributes, "confirmed": not self._coordinator.programs_unconfirmed}

    @property
    def is_on(self):
        """ Is on. """
        return bool(self._coordinator._sensors.get(self._sensor_key, False))

    async def async_turn_on(self, **kwargs):
        """ Turn on. """
        program = self.program
        await self.write_program(program["day"], program["hour"], program["minute"], True)
        self._attr_is_on = True
        self._coordinator._sensors[self._sensor_key] = True

    async def async_turn_off(self, **kwargs):
        """ Turn off. """
        program = self.program
        await self.write_program(program["day"], program["hour"], program["minute"], False)
        self._attr_is_on = False
        self._coordinator._sensors[self._sensor_key] = False

    def coordinator_update(self):
        if not self.has_program_data:
            return
        self._coordinator._sensors[self._sensor_key] = bool(self.program["on"])


class StellantisBatteryPreheatingSwitch(StellantisBaseEntity, SwitchEntity):
    """ Battery preheating: a remote command, its state comes from the vehicle. """

    @property
    def available(self):
        return self.available_command

    @property
    def is_on(self):
        status = (self._coordinator.data or {}).get("batteryPreheating", {}).get("status")
        return None if status is None else status == "Enabled"

    async def async_turn_on(self, **kwargs) -> None:
        await self._coordinator.send_battery_preheating_command(self.name, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._coordinator.send_battery_preheating_command(self.name, False)

    def coordinator_update(self):
        return True


class StellantisChargingScheduleSwitch(StellantisBaseEntity, SwitchEntity):
    """ Scheduled charging held by the vehicle: charge from the start time instead of at once. """

    @property
    def available(self):
        return self.available_command

    @property
    def is_on(self):
        return self._coordinator.charging_schedule_enabled

    async def async_turn_on(self, **kwargs) -> None:
        await self._coordinator.send_charging_schedule_command(self.name, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._coordinator.send_charging_schedule_command(self.name, False)

    def coordinator_update(self):
        return True
