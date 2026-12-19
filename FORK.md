# What this fork changes

A fork of [andreadegiovine/homeassistant-stellantis-vehicles](https://github.com/andreadegiovine/homeassistant-stellantis-vehicles)
that makes the vehicle's four preconditioning programs writable. It is not
proposed upstream, it is maintained here.

Read [docs/preconditioning.md](./docs/preconditioning.md) for what the feature
does and what was measured on a real car.

## Additions

| commit | what |
|---|---|
| Add writable preconditioning programs | a time, text and switch entity per slot, the `set_preconditioning_program` service, `services.yaml` |
| Let HACS install this fork from the branch | drops `zip_release` from `hacs.json`, since a fork has no release assets |
| Add a button to clear all preconditioning programs | resets all four slots, doubles as cancel during a run |
| Clear the preconditioning programs automatically | a switch, on by default, clearing after a run ends or when the car starts moving |
| Write several program slots in one command | batch writes, and the override that stops two quick writes racing each other |
| Document what the vehicle actually does | the measured behaviour |
| Retry the automatic clear with a backoff | backoff and fresh data only for the automatic clear, an override that follows its command, no resend into a running session, one notification per command |
| Clear only after the last slot, no stale resends | the automatic clear waits for the last slot of the day and then clears all four, a timeout reported more than 5 minutes late is not resent, a write that never gets a final status is notified |
| A start waits for the command in flight | the pending wait lasts 5 minutes after Accepted or Forwarded and ends at any final status, a preconditioning start pressed meanwhile is sent once that command is final, a refused command shows in the command status, `Duplicate` is notified |
| Look up devices without deprecated registry calls | `services.py` and the notification's vehicle name no longer use `DeviceEntry.config_entries` (gone in HA 2027.10) and `async_get_device` (gone in 2027.8) |
| Queue program writes, trust the vehicle data | program writes and the clear button wait for a command in flight like the start, a write or clear whose programs the vehicle reports counts as done despite a late Timeout |
| Wake a sleeping car first | a preconditioning command pressed while the vehicle data is more than 5 minutes old is preceded by up to three WakeUps, sent after the first that completes, and not sent at all if none does, with one notification |
| An activity sensor | `sensor.<vehicle>_activity`: waking, sending, waiting, preconditioning, unreachable, failed, programmed or idle, with the steps of the last hour as an attribute, for a status line on a dashboard |
| A WakeUp counts when the vehicle answers | a WakeUp that ends Timeout after the vehicle has sent newer data is booked `woken`, the wake loop stops at such data, and after three failed WakeUps the queue waits 10 more minutes for data that arrives late |
| Merge upstream 2026.11.2 | upstream split the coordinator into a shared one and one per cloud (PSA, Leapmotor, Uconnect); the fork's coordinator logic moved to `client/psa/preconditioning.py`, see below. Includes upstream's pycryptodome 4 fix, taken ahead as `fe4b103` |
| Survive a rejected remote command token | when Stellantis rejects the MQTT refresh token, new tokens are requested with an OTP code (like upstream PR #733 and the vendor app), retried after 12, 30 and 60 minutes; only then are remote commands disabled, and the reauth asks for the SMS code instead of a full login. The enrolment requests send the `client_secret` header like the app, and a 401 in the config flow no longer crashes it (upstream #728) |
| Merge upstream 2026.12.1 | upstream added the Stellantis "2.0" apps on the SSDP cloud (a new client, its own config flow), the `avg_speed_correction` switch, the `default_on` base switch, UTC timestamps for trips and MQTT, the OTP-before-reauth fallback (#733) and the OAuth authorization-code exchange fix (#731, form data). Carried over by hand: upstream's `PENDING_ACTION_TIMEOUT` moved 60 → 180, so the fork's `pending_action` split its "sent but nothing heard" guard out into `PENDING_ACTION_UNHEARD_TIMEOUT` (60); the base `StellantisBaseSwitch` now takes upstream's `default_on`; the MQTT refresh fallback keeps the fork's `MqttGrantsRejected` backoff instead of upstream's immediate reauth |
| A standalone OAuth login tool | `tools/stellantis_oauth_login.py` reimplements the PSA-brand login (Gigya SSO → OpenAM) in HTTP, for getting a fresh OAuth code when Stellantis revokes the OAuth refresh token, without the mobile app or the remote worker. Since Gigya gate the login behind a reCAPTCHA, it opens a Chromium window (you solve the reCAPTCHA and consent there) or, given a `glt_` token, runs headless. It reads `client_id`/`client_secret` from `configs.json` and redacts secrets in its `-v` log |

## Files this fork touches

Since the merge of upstream 2026.11.2 (30 November 2026), the fork's
coordinator logic lives in a file of its own,
`custom_components/stellantis_vehicles/client/psa/preconditioning.py`:
`PreconditioningCoordinator`, a subclass of upstream's `PsaVehicleCoordinator`,
which the PSA client builds instead of it. Where the fork changes what upstream
does it extends upstream's method through `super()`: `send_command`,
`update_command_history`, `_async_update_data`, `after_async_update_data` and
`apply_mqtt_event`.
Four methods it replaces outright, so an upstream change to them has to be
carried over by hand: `pending_action` (shared coordinator), and
`send_wakeup_command`, `get_programs` and `send_preconditioning_command` (PSA
coordinator). Leapmotor and Uconnect vehicles are not affected: their
coordinators are upstream's, and their entity lists leave out the fork's
entities.

Changed, so upstream edits to these can conflict:

- `custom_components/stellantis_vehicles/__init__.py` (registers the service)
- `custom_components/stellantis_vehicles/base.py` (only `StellantisBaseSwitch`'s default value and, at the end, `StellantisPreconditioningProgramEntity`)
- `custom_components/stellantis_vehicles/button.py`
- `custom_components/stellantis_vehicles/client/psa/client.py` (`coordinator_class`, the result-code branch of `_on_mqtt_message`, including a log line for code 113, the MQTT token refresh, and the 401 branch of `make_http_request`)
- `custom_components/stellantis_vehicles/client/psa/const.py` (`GET_OTP_HEADERS`, `MQTT_REJECTED_RETRY_DELAYS`)
- `custom_components/stellantis_vehicles/config_flow.py` (the reauth for remote commands only)
- `custom_components/stellantis_vehicles/client_base.py` (`hass_notify` with an id and details, `hass_dismiss_notification`)
- `custom_components/stellantis_vehicles/const.py` (`REAUTH_REMOTE_COMMANDS`, and one block of constants after `PENDING_ACTION_TIMEOUT`)
- `custom_components/stellantis_vehicles/switch.py`
- `custom_components/stellantis_vehicles/text.py`
- `custom_components/stellantis_vehicles/sensor.py`
- `custom_components/stellantis_vehicles/time.py`
- `custom_components/stellantis_vehicles/translations/en.json`
- `custom_components/stellantis_vehicles/translations/de.json`
- `custom_components/stellantis_vehicles/utils.py`
- `docs/PSA.md` (a features row and the section "Air conditioning programs", which were in the README before upstream moved its details there)
- `hacs.json`
- `tests/test_psa_setup.py` (`FORK_ENTITIES`: upstream freezes the entities of a PSA entry, the fork's come on top)

Added, so they never conflict:

- `FORK.md`
- `custom_components/stellantis_vehicles/client/psa/preconditioning.py`
- `custom_components/stellantis_vehicles/services.py`
- `custom_components/stellantis_vehicles/services.yaml`
- `docs/preconditioning.md`
- `tests_fork/` (`run_all.sh`, `stub.py` and the suites)
- `tools/sync-upstream.sh`
- `tools/stellantis_oauth_login.py` (the standalone OAuth login tool)

`README.md` and `info.md` are identical to upstream. The conflict risk is
highest in `client/psa/client.py`, `translations/en.json`, where the fork adds
keys inside existing sections, and in the four replaced methods above.

## Syncing with upstream

```
./tools/sync-upstream.sh --dry-run   # what is coming, and whether it overlaps
./tools/sync-upstream.sh             # fetch, merge, run the checks
git push
```

Merge rather than rebase. The fork is several commits deep, and a merge resolves
each conflict once where a rebase asks again for every commit. `git rerere` is
enabled in this clone, so a conflict resolved once resolves itself next time.
If a merge goes badly, `git merge --abort` puts everything back.

After pushing, Redownload in HACS and restart Home Assistant.

## Checking it still works

`./tests_fork/run_all.sh` runs thirteen offline suites covering the payload, the entities,
the service, the clear button, the automatic clearing, the batch write, the
resend after a timeout, the backoff and notifications of failed commands, and
late timeouts and writes that are never confirmed, a start pressed while
another command is in flight, program writes queued behind a wakeup, the
wakeups sent ahead of a command to a sleeping vehicle, writes the vehicle reports despite a failed status, the activity sensor, and WakeUps the vehicle answered despite a Timeout. They
need no Home Assistant install: `tests_fork/stub.py` fabricates the modules the code
imports. Run them after every merge.

They do not talk to a car. These need a vehicle and are worth repeating after a
merge that touches the command path. The first five were confirmed on
24 August 2026:

1. the entities read back the programs the car holds, confirmed
2. writing a slot is accepted, `command_status` reaching Complete, confirmed
3. the written program appears in the entities within a poll or two, confirmed
4. a two slot batch write leaves both slots set, confirmed. Two separate commands
   a second apart do not, which is why the batch exists
5. the clear button empties all four, confirmed
6. driving off clears the slots by itself, not yet seen
7. the automatic clear waits for the last slot of a group and then clears all
   four, not yet seen on a run the vehicle received
8. a timeout reported long after sending is not resent, confirmed on
   29 November 2026 (a write's timeout came 752 minutes late)
9. a write that never gets a final status is booked as `Not confirmed` and
   notified once, confirmed on 28 November 2026

The fork's suites live in `tests_fork/`, not `tests/`: upstream's CI runs `pytest`
over `tests/`, and `stub.py` replaces the `homeassistant` modules for the whole
process, which breaks upstream's real Home Assistant tests. Run those with
`pip install -r requirements_test.txt && pytest`.

## Things to recheck after a merge

Points where the fork leans on upstream internals, each broken once by an
upstream refactor that git merged without a conflict:

- the PSA client builds `coordinator_class`; it must stay
  `PreconditioningCoordinator`
- `send_command` in the shared coordinator sets `_pending_action_id` to the
  command it has just sent: the fork's `send_command` reads the action id from
  there. It must not await anything between booking the command and returning
- `update_command_history` in the shared coordinator books the update, ends the
  pending wait at a final status and disables a command answered
  `not_compatible`; the fork's override does the rest after it
- the four methods the fork replaces outright (see above): compare upstream's
  version with the fork point after every merge
- `services.py` finds a vehicle through `config_entry.runtime_data`
  (formerly `hass.data[DOMAIN]`) and its `async_get_coordinator_by_vin`. The
  service is registered in `async_setup`
- the coordinator reads vehicle data from `self.data`, and during an update from
  the `new_data` passed to `after_async_update_data`, since `self.data` still
  holds the previous cycle there. The automatic clear must use `new_data`
- `send_command` refuses a command while another one is pending. The automatic
  clear catches that and tries again on the next update. The fork changes
  upstream's `pending_action`: a final status ends it, Accepted and Forwarded
  keep it for 5 minutes, and a command sent but never answered (`sent_at` only)
  is stale after `PENDING_ACTION_UNHEARD_TIMEOUT` (60 s), not upstream's
  `PENDING_ACTION_TIMEOUT` (180 s, which also covers the in-progress case)
- `do_async` (now in `client_base.py`) takes `wait` as a keyword
- `services.py` reads a device's `config_entry_id` and falls back to
  `config_entries` on HA before 2026.x; `_vehicle_display_name` lists the
  entry's devices with `async_entries_for_config_entry`

## Known unknowns

- how long the vehicle refuses a manual start after a session ends. Seven
  minutes was not enough once
- whether the vehicle limits how many programs run between drives. Six ran, the
  seventh did nothing, and after a short drive the next two ran
- everything measured comes from one vehicle, an electric Opel

Answered since: `asap: "deactivate"` does stop a running session, so the refusal
on program writes during a session is doing real work.
