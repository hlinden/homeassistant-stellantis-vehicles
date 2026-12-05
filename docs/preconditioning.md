# Preconditioning programs

This is a fork addition, see [FORK.md](../FORK.md).

The vehicle stores four preconditioning programs. Each one is exposed as three entities, for the first program:

- **time.#####VIN#####_preconditioning_program_1_time**
- **text.#####VIN#####_preconditioning_program_1_days**, a comma separated list built from `Mon,Tue,Wed,Thu,Fri,Sat,Sun`
- **switch.#####VIN#####_preconditioning_program_1**

The time is the time the vehicle should be ready, not the time preconditioning starts. The vehicle decides how long in advance to start. Measured on one car: a program written at 17:59 with a time of 18:30 started preconditioning at 18:00 and stopped it at 18:31. Enabling a program whose time is nearer than the vehicle's lead time therefore starts preconditioning immediately.

A program can only be enabled once it has a time and at least one day. Writing a program is refused while preconditioning is running, because the write reuses the preconditioning command and could stop the running session.

The same values can be set from an automation:

```yaml
actions:
  - action: stellantis_vehicles.set_preconditioning_program
    data:
      device_id: 0123456789abcdef0123456789abcdef
      slot: 1
      days:
        - Mon
        - Tue
        - Wed
        - Thu
        - Fri
      time: "07:30:00"
      enabled: true
```

Several slots at once go in one call, which is written as a single command:

```yaml
actions:
  - action: stellantis_vehicles.set_preconditioning_program
    data:
      device_id: 0123456789abcdef0123456789abcdef
      programs:
        - slot: 1
          days: [Mon]
          time: "18:00:00"
          enabled: true
        - slot: 2
          days: [Mon]
          time: "18:25:00"
          enabled: true
```

Fields left out of the call keep the current value. Slots that belong together, such as a pair covering an hour, should go in one call with the `programs` field.

Two more entities handle the cleanup. **button.#####VIN#####_clear_preconditioning_programs** resets all four slots at once, and pressing it during a run also stops the run, since the command carries the same stop action as the preconditioning stop button. **switch.#####VIN#####_clear_preconditioning_programs_automatically**, on by default, clears all four slots once the last slot set for today has passed and no session is running, whether or not the vehicle ran for the slots. Nothing is cleared while another enabled slot for today is still to come, because a clear sent between two slots of a group kept the vehicle from starting the next one (see below). Only today's slots count, so a slot left over for another weekday does not hold the clear back; it is cleared along with the group. When the vehicle starts moving it clears all four at once, since the departure has happened. A write the vehicle has not reported yet is left alone, so a clear built from it cannot wipe it.

The automatic clear only acts on an update that brought fresh vehicle data, so a vehicle that has gone to sleep is not sent anything. When an attempt fails it is not resent 30 seconds later. The next attempt waits 5, then 15, then 30 minutes, and every 30 minutes after that, except that a run ending or the vehicle starting to move triggers one at once. After four failures in a row there is one notification, which is dismissed once a clear goes through. The attributes of the switch show where it stands: `state` (`idle`, `sending`, `waiting`), `failed_attempts`, `last_status`, `next_attempt` and `programs_unconfirmed`.

Program writes and clears from the button are watched: one that never gets a final status (Accepted, then nothing) is booked as `Not confirmed` in the command status and raises a notification once the entities fall back, so it is known that the programmed preconditioning will not happen. A timeout that the platform reports late for it does not notify again.

Each program switch has a `confirmed` attribute. It is false while the entities show a write or clear that the vehicle has not reported yet. When that command finally fails, the entities go back to what the vehicle holds, so a clear that never arrived is not shown as done.

A command that failed raises one notification per vehicle and command, naming both and the status, instead of a new one on every failure. It is dismissed when the same command later completes. A timeout that is about to be resent is not notified, and neither is a single failed automatic clear.

Only one command is in flight at a time. After it is sent, the next one waits 60 seconds if nothing comes back, and 5 minutes once the platform has answered Accepted or Forwarded, since the vehicle can take minutes from there. Any final status, `Not confirmed` included, ends the wait at once. A command refused for that reason shows as `Not sent - another command is pending` in the command status. The preconditioning commands are the exception: a start, a program write (service or entities) or the clear button pressed while another command is in flight is shown as `Waiting for the previous command` and sent as soon as that command is final, with the programs as they stand then. Several wait in the order they came. A wakeup followed by a program write is the natural sequence, and the vehicle can fall asleep again within five minutes of a wakeup, so the write goes out right after the wakeup's Complete. A write that cannot be written (no time, no weekday, a session running) still fails at once. A stop pressed meanwhile cancels a waiting start, the clear button replaces anything waiting, and after 20 minutes of waiting a command is dropped and notified.

A preconditioning command pressed while the vehicle is asleep, meaning its last data (or MQTT event) is more than 5 minutes old, is preceded by a WakeUp. If the WakeUp does not complete, a second and then a third follow, and the command goes out right after the first one that completes, or as soon as the vehicle has sent data stamped after the first WakeUp, whatever status the WakeUps end with. When all three fail, the commands wait 10 minutes more without further WakeUps, in case such data arrives late, and go out if it does. Commands pressed meanwhile join them. If nothing comes, nothing is sent and there is one notification, `Vehicle not reachable`, listing what was not sent. It is dismissed by the next WakeUp that goes through. While the vehicle is being woken, the 20 minute limit on waiting does not apply. A WakeUp that only failed on the way is not notified. After a WakeUp that went through, further commands within 5 minutes need none. When the WakeUp is rate limited (6 per 20 minutes, manual ones included), the command goes out without one. The automatic clear never wakes the vehicle; it only acts on fresh data anyway.

**sensor.#####VIN#####_activity** says what the integration is doing with the vehicle right now, for a status line on a dashboard. Its state, most pressing first: `waking` (a WakeUp is on its way; attributes `attempt` and `attempts_max`), `sending` (a command is on its way; `command`, and `status` with the raw code such as `900` or `903`), `waiting` (commands queued; `waiting` lists them, also shown while waking or sending), `preconditioning` (a session runs), `unreachable` (waking failed, for 30 minutes), `failed` (the last command finally failed, for 30 minutes; `command`, `status`), `programmed` (an enabled program is still to come; `next_program`), `idle`. The attribute `steps` lists the command history of the last hour, newest first, each with `time`, `command`, the raw `status` and its English `label`, so a dashboard can word every step itself.

A program write or clear that ends in a failure while the vehicle data shows the programs it wrote is booked as `Done - the vehicle reports the programs`, without a resend or a notification. One already notified is dismissed when the vehicle data shows its programs later, within an hour of sending. In the same way a WakeUp, from the button or the integration, that ends in a failure while the vehicle has sent data stamped after it is booked as `Done - the vehicle has sent data since` (status `woken`), and the activity sensor does not report it as failed. `Duplicate`, the vehicle refusing a command because it is still busy with another, is notified like any other failure.

What was measured on one vehicle, an electric Opel, and may differ on yours:

- The vehicle starts preconditioning about 30 minutes before the programmed time. A program written for a time nearer than that starts it immediately, and it runs until the programmed time rather than for a fixed duration.
- The vehicle does not act on a second command sent moments after the first. Slots that belong together must go in one call.
- After a session ends, the vehicle refuses a manual start for a while. A session of 32 minutes was followed by a refusal 7 minutes later, reported as `Preconditioning start: Error`. How long that lasts is unknown, and it applies to the preconditioning buttons as much as to programs.
- Programs do chain, but not always. Two slots ready at 06:03 and 06:28 both ran, the second starting 10 minutes after the first ended. The evening before, the same pairing at 21:09 and 21:34 produced nothing for the second slot: no session, no wallbox draw, no command. Six sessions had run since the vehicle was last driven, and after a very short drive the next two ran normally, so a limit on runs between drives is the likeliest explanation. Unconfirmed.
- How far ahead the vehicle starts varies. It began 15 minutes before the programmed time twice on a cold morning, and 24 to 31 minutes before on the previous evening. Chaining slots 25 minutes apart therefore left a 10 minute gap with nothing running.
- The clear button stops a running session. Pressing it at 19:48:35 ended a session 14 seconds later. Since every program write carries the same stop action, a write during a session would very likely stop it too, which is what the refusal on program writes protects against.
- A command sent while the vehicle is asleep can time out and is then lost. A write at 05:33 went Accepted, Wakeup Vehicle, Timeout, and nothing had changed. Program writes and clears from the button are now sent once more 30 seconds after a timeout. Only those, because they set state and can be sent twice without doing anything twice. And only when the timeout arrives within 5 minutes of sending: the platform has reported timeouts 19 and 23 hours late, and resending then wrote a day old set of programs to the vehicle (25 and 27 November 2026). The resend is dropped if a session has started in the meantime, since it carries the stop action. A clear pressed during a run is still resent. The platform already attempts a wakeup as part of every command, so the retry does not send one of its own: wakeups are rate limited and drain the service battery.
- A written program takes a minute or two to appear in the entities, because they follow what the vehicle reports. Until it does, the integration answers with what it last wrote, so a second write does not undo the first.
- Clears do not always reach the vehicle, but the clear payload itself is fine. Four clears went Accepted, Forwarded, Complete within seconds (16 and 18 November 2026, including one sent 16 minutes after a session had ended). Every one that failed went Accepted then Timeout about two minutes later, with no Forwarded, so the platform never reached the vehicle. On 16 November that lasted 50 minutes after a morning run, and then a clear went through. What decides it is unknown. `Duplicate` came back when a second identical clear was sent while the platform still held the first.
- A clear sent when one slot of a group ends keeps the vehicle from starting the next slot. In four runs of four slots 15 minutes apart (24 to 26 November 2026), the slot right after every automatic clear did not run, while slots with no clear before them did. A session ends at its ready time, which is when the vehicle would start the next slot. Whether the stop action or the rewrite of the programs is to blame is not known. This is why the automatic clear now waits for the last slot of the day.
- A start sent while a clear was still on its way did nothing. On 27 November 2026 a clear went Accepted, and Forwarded only two minutes later. A start pressed 22 seconds after Accepted was refused as pending, a second one after 100 seconds went out because the 60 second wait had run out, and came back `Duplicate` within a second. Whether the vehicle objected to a second command or to the programs the start carries, written while the clear was being applied, is not known. This is why the start now waits for the command before it.
- A command can end `Timeout` after the vehicle has acted on it. On 30 November 2026 a program write went Accepted then Timeout, its resend went Accepted and Forwarded, the vehicle reported the programs a minute later and started the first slot, and the resend still ended Timeout two and a half minutes after Forwarded.
- A WakeUp can end `Timeout` although the vehicle woke. On 5 December 2026 the vehicle sent fresh data a minute after a WakeUp was accepted, and the WakeUp still ended Timeout 70 seconds later. On 3 December the vehicle sent data 7 seconds after the first of three WakeUps that all timed out, but the cloud served that data only 11½ minutes later, after the integration had given up on the write.
- A wakeup does not keep the vehicle awake for long. The same morning a WakeUp timed out, the second one went through, and a program write sent five minutes later timed out again; its resend 30 seconds later went through.
