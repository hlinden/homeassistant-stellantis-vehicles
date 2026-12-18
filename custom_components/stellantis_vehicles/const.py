import os
import json

from homeassistant.const import ( UnitOfTemperature, UnitOfLength, UnitOfTime, PERCENTAGE, UnitOfEnergy, UnitOfSpeed, UnitOfVolume, EntityCategory )
from homeassistant.components.sensor.const import ( SensorDeviceClass, SensorStateClass )
from homeassistant.components.binary_sensor import BinarySensorDeviceClass

DOMAIN = "stellantis_vehicles"

with open(os.path.dirname(os.path.abspath(__file__)) + "/manifest.json", "r") as f:
    manifest = json.load(f)
    # A pre-release manifest version carries a "-beta.N" suffix (e.g. "2026.8.1-beta.3").
    INTEGRATION_IS_BETA = "-beta" in manifest["version"]
    versions = manifest["version"].split("-beta")[0].split(".")
    minor = int(versions[1])
    if minor < 10:
        minor = f"0{minor}"
    patch = int(versions[2])
    if patch < 10:
        patch = f"0{patch}"
    INTEGRATION_VERSION = int(f"{versions[0]}{minor}{patch}")
    # The full version, betas included: the card URL changes with every
    # release, so browsers do not keep running the card of a previous one.
    CARD_URL = f"/stellantis_vehicles/{manifest['version']}/stellantis-vehicle-card.js"

KWH_CORRECTION = 1.343
MS_TO_KMH_CONVERSION = 3.6

ABRP_URL = "https://api.iternio.com/1/tlm/send"
ABRP_API_KEY = "1e28ad14-df16-49f0-97da-364c9154b44a"

# Which cloud client (see client/) serves a config entry; absent on entries
# created before clients existed, which are PSA.
FIELD_CLIENT = "client"
CLIENT_PSA = "psa"

# Entities only some clients can serve: created for the vehicles whose
# coordinator declares them (see supports()), never by default.
CLIENT_SPECIFIC_ENTITIES = {
    "switch": {"battery_preheating", "battery_charging_schedule"}
}

FIELD_MOBILE_APP = "mobile_app"
FIELD_COUNTRY_CODE = "country_code"
FIELD_OAUTH_MANUAL_MODE = "oauth_manual_mode"
FIELD_OAUTH_CODE = "oauth_code"
FIELD_OAUTH_CODE_URL = "oauth_code_url"
FIELD_REMOTE_COMMANDS = "remote_commands"
# Marks a reauth flow that only has to activate the remote commands again.
REAUTH_REMOTE_COMMANDS = "reauth_remote_commands"
FIELD_SMS_CODE = "sms_code"
FIELD_PIN_CODE = "pin_code"
FIELD_NOTIFICATIONS = "notifications"
FIELD_ANONYMIZE_LOGS = "anonymize_logs"
FIELD_MQTT_LIVE_UPDATES = "mqtt_live_updates"
FIELD_RECONFIGURE = "reconfigure"

PLATFORMS = [
    "binary_sensor",
    "button",
    "device_tracker",
    "number",
    "switch",
    "sensor",
    "text",
    "time"
]

UPDATE_INTERVAL = 60 # seconds

# Shortest distance (km) recorded as a trip built from the statuses.
TRIP_MIN_DISTANCE = 0.1

# Seconds to wait before each retry of the supported features lookup.
SUPPORTED_FEATURES_RETRY_DELAYS = (30, 120, 600)

# Consecutive empty vehicle-status responses before the account vehicle list is
# re-fetched to check whether the vehicle was unpaired.
EMPTY_STATUS_LIMIT = 3

# Maximum number of entries kept in a coordinator's command history. Without a
# cap, every sent command would stay in memory (and be re-sorted on every
# coordinator update) for as long as the coordinator lives.
COMMAND_HISTORY_LIMIT = 50

# process_code values that report a step of a command's lifecycle without
# resolving it ("accepted", "vehicle asleep", "forwarded to vehicle"): a
# command sent to the vehicle keeps blocking further remote commands (see
# pending_action) through these.
COMMAND_STATUS_STILL_IN_PROGRESS = ("900", "901", "903")

# result_code values of a command that went through, so resp_data reports its
# outcome rather than a failure reason.
COMMAND_STATUS_SUCCESS = ("0", "1")

# Seconds since a sent command was last updated before it is treated as
# stale and no longer blocks further commands (see pending_action), even
# though no final status ever arrived for it (e.g. the MQTT connection
# dropped before the vehicle's actual response could arrive). Stellantis sends
# its final answer up to about 2 minutes after the last in-progress step
# (e.g. 901 at +1s, then 300 "request time out" at +2min07s), so a shorter
# timeout let a new command go out while the vehicle was still handling the
# previous one.
PENDING_ACTION_TIMEOUT = 180

# This fork's pending_action has a shorter guard for a command that was sent
# but got no MQTT answer at all (not even Accepted): after this long it is
# treated as stale and stops blocking further commands, even though no final
# status ever arrived (e.g. the MQTT connection dropped before the vehicle's
# response). Upstream's PENDING_ACTION_TIMEOUT above also covers the
# Accepted/Forwarded case, which the fork keeps separate below.
PENDING_ACTION_UNHEARD_TIMEOUT = 60

# The same, once the platform has answered Accepted or Forwarded. The vehicle
# can take minutes from there: a clear was Accepted and only Forwarded two
# minutes later, and a start sent in between was answered "Duplicate"
# (measured 27 November 2026). A final status ends the wait at once.
PENDING_ACTION_IN_PROGRESS_TIMEOUT = 300

# A preconditioning start, program write or clear pressed while another
# command is in flight waits for it rather than being refused, and is dropped
# if that takes longer than this.
PRECONDITIONING_QUEUE_MAX_WAIT = 1200

# Seconds between checks whether a queued command can go out, while nothing
# else (a status of the command it waits for, an update) gets there first.
PRECONDITIONING_QUEUE_CHECK = 30

# Vehicle data older than this many seconds means the vehicle is asleep, and a
# preconditioning command pressed by the user is preceded by a wakeup. Measured
# 30 November 2026: the vehicle fell asleep again about five minutes after a
# wakeup that went through, and a write sent then timed out.
PRECONDITIONING_WAKEUP_DATA_AGE = 300

# WakeUps sent in a row before giving up. The platform's own wake attempt that
# comes with every command did not wake the vehicle, nor did a first explicit
# WakeUp; the second one did (30 November 2026). Nothing is sent once all of
# them have failed.
PRECONDITIONING_WAKEUP_ATTEMPTS = 3

# The activity sensor (see PreconditioningCoordinator.activity): how long a
# failure or an unreachable vehicle stays its state, and how far back its
# list of steps goes.
ACTIVITY_RESULT_KEEP = 1800
ACTIVITY_STEPS_WINDOW = 3600
ACTIVITY_STEPS_MAX = 12

# Command-status entries for commands that never went out: one refused because
# another command was still pending, one queued behind it, one dropped.
COMMAND_STATUS_REFUSED_PENDING = "refused_pending"
COMMAND_STATUS_QUEUED = "queued"
COMMAND_STATUS_QUEUE_DROPPED = "queue_dropped"

# Booked for a program write or clear that ended in a failure (Timeout,
# Not confirmed) while the vehicle data shows the programs it wrote: the
# vehicle got it. Measured 30 November 2026: a resend went Forwarded, the
# vehicle reported the programs and started the first slot, and the command
# still ended Timeout two minutes later.
COMMAND_STATUS_LANDED = "landed"

# How long after sending a failed program write is still checked against the
# vehicle data, see COMMAND_STATUS_LANDED.
COMMAND_LANDED_WINDOW = 3600

# Booked for a WakeUp that ended in a failure (Timeout) while the vehicle has
# sent data since it was sent: it woke up. Measured 3 and 5 December 2026: the
# vehicle answered the first WakeUp with fresh data within a minute, and the
# WakeUp still ended Timeout one to two minutes later. The data can also reach
# the cloud late: data the vehicle stamped 20:01:10 was served at 20:12:48.
COMMAND_STATUS_WOKEN = "woken"

# The command that wakes the vehicle, see send_wakeup_command.
WAKEUP_SERVICE = "/VehCharge/state"

# After the last of the PRECONDITIONING_WAKEUP_ATTEMPTS WakeUps has failed,
# the waiting commands are kept this many seconds more, without further
# WakeUps, in case data from the vehicle turns up late and shows that it woke
# after all (see COMMAND_STATUS_WOKEN). They go out as soon as it does.
PRECONDITIONING_WAKEUP_GRACE = 600

PRECONDITIONING_SERVICE = "/ThermalPrecond"
PRECONDITIONING_PROGRAM_SLOTS = [1, 2, 3, 4]
PRECONDITIONING_PROGRAM_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Placeholder written by the API for an unused or disabled slot. Both values are
# out of range for a real time, the vehicle uses them to mark "no program here".
PRECONDITIONING_PROGRAM_DISABLED_HOUR = 34
PRECONDITIONING_PROGRAM_DISABLED_MINUTE = 7

# "asap" is mandatory in the /ThermalPrecond payload, there is no documented
# value that means "only store the programs". "deactivate" is used because it
# does not start a session of its own: a write sent with it was accepted by the
# vehicle and only the program took effect. It is still unverified whether it
# cancels a session that is already running, so program writes are refused while
# preconditioning is on.
PRECONDITIONING_PROGRAM_ASAP = "deactivate"

# The vehicle needs a while to report a program back. Until it does,
# get_programs() answers with what was last written, so that two writes in a
# row do not build their payloads from the same stale data. The override
# follows the command that wrote it: it is dropped as soon as that command
# finally fails, and otherwise after this many seconds without news of it (no
# status while in progress, or the vehicle data not following a Complete).
PRECONDITIONING_PROGRAMS_OVERRIDE_TTL = 300

# A command sent to a sleeping vehicle can come back as a timeout, and is then
# lost. Program writes are resent once after this many seconds.
COMMAND_RETRY_DELAY = 30

# A timeout is only resent if it arrives within this many seconds of the
# command being sent. The platform sometimes reports a timeout hours late, and
# a resend then wrote programs that had been written a day earlier and had long
# been replaced or given up on (measured 25 and 27 November 2026, 19 and 23 h).
COMMAND_RETRY_MAX_AGE = 300

# Status booked for a program write or clear that never got a final status
# within PRECONDITIONING_PROGRAMS_OVERRIDE_TTL (see _check_unconfirmed_commands).
COMMAND_STATUS_UNCONFIRMED = "unconfirmed"

# Seconds the automatic clear waits after a failed attempt before the next
# one, by number of failures so far; the last step repeats. An attempt is only
# made on an update that brought fresh vehicle data, so an asleep vehicle is
# not sent anything. Measured: clears timed out for 50 minutes after a run and
# then went through, so retrying is worth it, but every command makes the
# platform try a wakeup, which is rate limited and drains the service battery.
PRECONDITIONING_AUTO_CLEAR_BACKOFF = (300, 900, 1800)

# Failed automatic clears in a row after which the user is notified. Earlier
# failures are not reported: the next attempt is already scheduled.
PRECONDITIONING_AUTO_CLEAR_NOTIFY_AFTER = 4

# result codes that end a command unsuccessfully and are reported to the user.
# "502" (Duplicate) is the vehicle refusing a command because it is still busy
# with another one: the command does nothing.
COMMAND_STATUS_NOTIFY = ("300", "500", "502", "not_compatible", "failed")

SERVICE_SET_PRECONDITIONING_PROGRAM = "set_preconditioning_program"
VEHICLE_TYPE_ELECTRIC = "Electric"
VEHICLE_TYPE_HYBRID = "Hybrid"
VEHICLE_TYPE_THERMIC = "Thermic"
VEHICLE_TYPE_HYDROGEN = "Hydrogen"

SENSORS_DEFAULT = {
    "vehicle" : {
        "icon" : "mdi:car",
    },
    "service_battery_voltage" : {
        "icon" : "mdi:car-battery",
        "unit_of_measurement" : PERCENTAGE,
        "device_class": SensorDeviceClass.BATTERY,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["battery", "voltage"],
        "updated_at_map" : ["battery", "createdAt"]
    },
    "temperature" : {
        "icon" : "mdi:thermometer",
        "unit_of_measurement" : UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["environment", "air", "temp"],
        "updated_at_map" : ["environment", "air", "createdAt"]
    },
    "mileage" : {
        "icon" : "mdi:road-variant",
        "unit_of_measurement" : UnitOfLength.KILOMETERS,
        "device_class": SensorDeviceClass.DISTANCE,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "value_map" : ["odometer", "mileage"],
        "updated_at_map" : ["odometer", "createdAt"]
    },
    "speed" : {
        "icon" : "mdi:speedometer",
        "unit_of_measurement" : UnitOfSpeed.KILOMETERS_PER_HOUR,
        "device_class": SensorDeviceClass.SPEED,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["kinetic", "speed"],
        "updated_at_map" : ["kinetic", "createdAt"]
    },
    "autonomy" : {
        "icon" : "mdi:map-marker-distance",
        "unit_of_measurement" : UnitOfLength.KILOMETERS,
        "device_class": SensorDeviceClass.DISTANCE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "autonomy"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"]
    },
    "battery" : {
        "unit_of_measurement" : PERCENTAGE,
        "device_class": SensorDeviceClass.BATTERY,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "level"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_health_resistance" : {
        "icon" : "mdi:battery-heart-variant",
        "unit_of_measurement" : PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "battery", "health", "resistance"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_health_capacity" : {
        "icon" : "mdi:battery-heart-variant",
        "unit_of_measurement" : PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "battery", "health", "capacity"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_charging_rate" : {
        "icon" : "mdi:flash",
        "unit_of_measurement" : UnitOfSpeed.KILOMETERS_PER_HOUR,
        "device_class": SensorDeviceClass.SPEED,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "chargingRate"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_charging_type" : {
        "icon" : "mdi:lightning-bolt",
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "chargingMode"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
     "battery_charging_end" : {
        "icon" : "mdi:battery-check",
        "device_class" : SensorDeviceClass.TIMESTAMP,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "remainingTime"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "available" : [{"battery_charging": "InProgress"}],
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
     },
     "battery_capacity" : {
        "icon" : "mdi:battery-arrow-up",
        "unit_of_measurement" : UnitOfEnergy.KILO_WATT_HOUR,
        "device_class" : SensorDeviceClass.ENERGY_STORAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "battery", "load", "capacity"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "suggested_display_precision": 2,
        "engine": [VEHICLE_TYPE_ELECTRIC]
     },
     "battery_residual" : {
        "icon" : "mdi:battery-arrow-up-outline",
        "unit_of_measurement" : UnitOfEnergy.KILO_WATT_HOUR,
        "device_class" : SensorDeviceClass.ENERGY_STORAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "battery", "load", "residual"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "suggested_display_precision": 2,
        "engine": [VEHICLE_TYPE_ELECTRIC]
     },
    "fuel" : {
        "icon": "mdi:gas-station",
        "unit_of_measurement" : PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Fuel"}, "level"],
        "updated_at_map" : ["energy", {"type":"Fuel"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "fuel_autonomy" : {
        "icon" : "mdi:map-marker-distance",
        "unit_of_measurement" : UnitOfLength.KILOMETERS,
        "device_class": SensorDeviceClass.DISTANCE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Fuel"}, "autonomy"],
        "updated_at_map" : ["energy", {"type":"Fuel"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "fuel_consumption_total" : {
        "icon": "mdi:gas-station-outline",
        "unit_of_measurement" : UnitOfVolume.LITERS,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "value_map" : ["energies", {"type":"Fuel"}, "extension", "fuel", "consumptions", "total"],
        "updated_at_map" : ["energy", {"type":"Fuel"}, "updatedAt"],
         "suggested_display_precision": 2,
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "fuel_consumption_instant" : {
        "icon": "mdi:gas-station-outline",
        "unit_of_measurement" : UnitOfVolume.LITERS+"/100"+UnitOfLength.KILOMETERS,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["energies", {"type":"Fuel"}, "extension", "fuel", "consumptions", "instant"],
        "updated_at_map" : ["energy", {"type":"Fuel"}, "updatedAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "coolant_temperature" : {
        "icon": "mdi:coolant-temperature",
        "unit_of_measurement" : UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["engines", 0, "extension", "thermic", "coolant", "temp"],
        "updated_at_map" : ["engines", 0, "createdAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "oil_temperature" : {
        "icon": "mdi:oil-temperature",
        "unit_of_measurement" : UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["engines", 0, "extension", "thermic", "oil", "temp"],
        "updated_at_map" : ["engines", 0, "createdAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "air_temperature" : {
        "icon": "mdi:thermometer-lines",
        "unit_of_measurement" : UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["engines", 0, "extension", "thermic", "air", "temp"],
        "updated_at_map" : ["engines", 0, "createdAt"],
        "engine": [VEHICLE_TYPE_THERMIC, VEHICLE_TYPE_HYBRID]
    },
    "driving_behavior" : {
        "icon": "mdi:steering",
        "value_map" : ["drivingBehavior", "mode"],
        "updated_at_map" : ["drivingBehavior", "createdAt"]
    },
    "mileage_before_maintenance" : {
        "icon" : "mdi:car-wrench",
        "unit_of_measurement" : UnitOfLength.KILOMETERS,
        "device_class": SensorDeviceClass.DISTANCE,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["maintenance", "mileageBeforeMaintenance"],
        "updated_at_map" : ["maintenance", "updatedAt"]
    },
    "days_before_maintenance" : {
        "icon" : "mdi:calendar-clock",
        "unit_of_measurement" : UnitOfTime.DAYS,
        "device_class": SensorDeviceClass.DURATION,
        "state_class": SensorStateClass.MEASUREMENT,
        "value_map" : ["maintenance", "daysBeforeMaintenance"],
        "updated_at_map" : ["maintenance", "updatedAt"]
    }
}

BINARY_SENSORS_DEFAULT = {
    "moving" : {
        "icon" : "mdi:car-traction-control",
        "value_map" : ["kinetic", "moving"],
        "updated_at_map" : ["kinetic", "createdAt"],
        "device_class" : BinarySensorDeviceClass.MOVING,
        "on_value": True
    },
    "doors" : {
        "icon" : "mdi:car-door-lock",
        "value_map" : ["doorsState", "lockedStates"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.LOCK,
        "on_value": "Unlocked"
    },
    "door_trunk" : {
        "icon" : "mdi:car-back",
        "value_map" : ["doorsState", "opening", {"identifier":"Trunk"}, "state"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.DOOR,
        "on_value": "Open"
    },
    "door_driver" : {
        "icon" : "mdi:car-door",
        "value_map" : ["doorsState", "opening", {"identifier":"Driver"}, "state"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.DOOR,
        "on_value": "Open"
    },
    "door_passenger" : {
        "icon" : "mdi:car-door",
        "value_map" : ["doorsState", "opening", {"identifier":"Passenger"}, "state"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.DOOR,
        "on_value": "Open"
    },
    "door_rear_left" : {
        "icon" : "mdi:car-door",
        "value_map" : ["doorsState", "opening", {"identifier":"RearLeft"}, "state"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.DOOR,
        "on_value": "Open"
    },
    "door_rear_right" : {
        "icon" : "mdi:car-door",
        "value_map" : ["doorsState", "opening", {"identifier":"RearRight"}, "state"],
        "updated_at_map" : ["doorsState", "createdAt"],
        "device_class" : BinarySensorDeviceClass.DOOR,
        "on_value": "Open"
    },
    "belt_driver" : {
        "icon" : "mdi:seatbelt",
        "value_map" : ["safety", "beltStatus", {"id":"Driver"}, "belt"],
        "updated_at_map" : ["safety", "createdAt"],
        "device_class" : BinarySensorDeviceClass.SAFETY,
        "on_value": "Omission"
    },
    "belt_passenger" : {
        "icon" : "mdi:seatbelt",
        "value_map" : ["safety", "beltStatus", {"id":"Passenger"}, "belt"],
        "updated_at_map" : ["safety", "createdAt"],
        "device_class" : BinarySensorDeviceClass.SAFETY,
        "on_value": "Omission"
    },
    "battery_plugged" : {
        "icon" : "mdi:power-plug-battery",
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "plugged"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "device_class" : BinarySensorDeviceClass.PLUG,
        "on_value": True,
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_charging" : {
        "icon" : "mdi:battery-charging-medium",
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "status"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "device_class" : BinarySensorDeviceClass.BATTERY_CHARGING,
        "on_value": "InProgress",
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "battery_charging_limit" : {
        "icon" : "mdi:battery-lock",
        "value_map" : ["energies", {"type":"Electric"}, "extension", "electric", "charging", "type"],
        "updated_at_map" : ["energy", {"type":"Electric"}, "updatedAt"],
        "on_value": "Partial",
        "engine": [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]
    },
    "engine" : {
        "icon" : "mdi:power",
        "value_map" : ["ignition", "type"],
        "updated_at_map" : ["ignition", "createdAt"],
        "device_class" : BinarySensorDeviceClass.POWER,
        "on_value": "StartUp"
    },
    "preconditioning" : {
        "icon" : "mdi:air-conditioner",
        "value_map" : ["preconditioning", "airConditioning", "status"],
        "updated_at_map" : ["preconditioning", "airConditioning", "createdAt"],
        "device_class" : BinarySensorDeviceClass.POWER,
        "on_value": "Enabled"
    },
    "alarm" : {
        "icon" : "mdi:alarm-light",
        "value_map" : ["alarm", "status", "activation"],
        "updated_at_map" : ["alarm", "status", "createdAt"],
        "device_class" : BinarySensorDeviceClass.RUNNING,
        "on_value": "Active"
    },
    "privacy" : {
        "icon" : "mdi:eye-off",
        "value_map" : ["privacy", "state"],
        "updated_at_map" : ["privacy", "createdAt"],
        "entity_category" : EntityCategory.DIAGNOSTIC,
        "on_value": "Full"
    },
    "daylight" : {
        "icon" : "mdi:weather-sunny",
        "device_class": BinarySensorDeviceClass.LIGHT,
        "value_map" : ["environment", "luminosity", "day"],
        "updated_at_map" : ["environment", "luminosity", "createdAt"],
        "on_value": True
    }
}

TRANSLATION_PLACEHOLDERS = {
    "oauth_remote_link": "https://github.com/andreadegiovine/homeassistant-stellantis-vehicles-worker-v2",
    "oauth_token_doc_link": "https://github.com/andreadegiovine/homeassistant-stellantis-vehicles?tab=readme-ov-file#oauth2-code",
    "otp_nokmaxnbtools_doc_link": "https://github.com/andreadegiovine/homeassistant-stellantis-vehicles?tab=readme-ov-file#otp-error---nokmaxnbtools"
}
