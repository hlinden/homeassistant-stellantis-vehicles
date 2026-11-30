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

## Files this fork touches

Changed, so upstream edits to these can conflict:

- `README.md`
- `custom_components/stellantis_vehicles/__init__.py`
- `custom_components/stellantis_vehicles/base.py`
- `custom_components/stellantis_vehicles/button.py`
- `custom_components/stellantis_vehicles/const.py`
- `custom_components/stellantis_vehicles/stellantis.py` (`hass_notify` and the result-code branch of `_on_mqtt_message`, including a log line for code 113)
- `custom_components/stellantis_vehicles/switch.py`
- `custom_components/stellantis_vehicles/text.py`
- `custom_components/stellantis_vehicles/sensor.py`
- `custom_components/stellantis_vehicles/time.py`
- `custom_components/stellantis_vehicles/translations/en.json`
- `custom_components/stellantis_vehicles/translations/de.json`
- `custom_components/stellantis_vehicles/utils.py`
- `hacs.json`

Added, so they never conflict:

- `FORK.md`
- `custom_components/stellantis_vehicles/services.py`
- `custom_components/stellantis_vehicles/services.yaml`
- `docs/preconditioning.md`
- `tests_fork/run_all.sh`
- `tests_fork/stub.py`
- `tests_fork/test_activity.py`
- `tests_fork/test_auto_clear.py`
- `tests_fork/test_auto_clear_retry.py`
- `tests_fork/test_batch_write.py`
- `tests_fork/test_clear_programs.py`
- `tests_fork/test_command_retry.py`
- `tests_fork/test_program_entities.py`
- `tests_fork/test_programs_payload.py`
- `tests_fork/test_service.py`
- `tests_fork/test_sleeping_car.py`
- `tests_fork/test_stale_resend.py`
- `tests_fork/test_start_during_pending.py`
- `tools/sync-upstream.sh`

The heaviest conflict risk is `custom_components/stellantis_vehicles/base.py`,
where the fork adds coordinator methods and one block inside
`after_async_update_data`, and `translations/en.json`, where it adds keys inside
existing sections. `README.md` is kept to five lines on purpose, with the detail
in `docs/`, because upstream edits its README often. `info.md` is deliberately
left identical to upstream: `hacs.json` sets `render_readme`, so HACS shows
`README.md` and `info.md` is dead weight that would only double the conflicts.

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

`./tests_fork/run_all.sh` runs twelve offline suites covering the payload, the entities,
the service, the clear button, the automatic clearing, the batch write, the
resend after a timeout, the backoff and notifications of failed commands, and
late timeouts and writes that are never confirmed, a start pressed while
another command is in flight, program writes queued behind a wakeup, the
wakeups sent ahead of a command to a sleeping vehicle, writes the vehicle reports despite a failed status, and the activity sensor. They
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

- `services.py` finds a vehicle through `config_entry.runtime_data`
  (formerly `hass.data[DOMAIN]`). The service is registered in `async_setup`
- the coordinator reads vehicle data from `self.data`, and during an update from
  the `new_data` passed to `after_async_update_data`, since `self.data` still
  holds the previous cycle there. The automatic clear must use `new_data`
- `send_command` refuses a command while another one is pending. The automatic
  clear catches that and tries again on the next update. The fork changes
  upstream's `pending_action`: a final status ends it, Accepted and Forwarded
  keep it for 5 minutes
- `stellantis.do_async` takes `wait` as a keyword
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
