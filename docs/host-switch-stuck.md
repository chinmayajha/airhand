# Open fault: the board stays on a host that it dropped

Status: **open**. The cause is not known. This record holds everything that is known, so that the work can continue later without a new investigation.

Found on firmware 0.2.2 (ESP-IDF v5.5.6, original ESP32, Bluedroid, dual mode).

## What the user sees

1. A phone holds the board for some minutes. Keys and sound work.
2. The client asks for another host (`Dongle.use`, the `use` command).
3. The new host never connects. `use` fails with `HostUnavailable`.
4. Every key or pointer command after that fails with `busy -12`.
5. `status` continues to report `conn=yes`.
6. No phone can connect, because the board does not advertise.
7. Only a restart of the board (power, or `airhand setup --force`) ends the state.

## How to get out of it today

Restart the board. No command on the serial link recovers it.

To make the fault less likely, select the host at the start of a session and do not change it after some idle minutes.

## Conditions

| Condition | Result |
| --- | --- |
| iPhone holds the board for 7 minutes, then `use` of an Android phone | Fails. Seen in 5 of 5 runs. |
| iPhone holds the board for 30 seconds, then `use` of the Android phone | Works. The drop is confirmed in 91 ms. |
| Switches on a link that is seconds old, both directions | Work in 0.8 s to 3.6 s. |
| Android phone holds the board for some minutes, then `use` of the iPhone | Worked in the one run that was made. Not enough runs to call it safe. |

The shortest idle time that fails is not known. It is between 30 seconds and 7 minutes.

The link is healthy until the drop. In each failing run, 21 key presses, one each 20 seconds, arrived at the iPhone during the 7 minutes.

## What happens inside

The `use` command calls `esp_ble_gap_disconnect` for the current host. It returns 0. The stack then does these steps (`L2CA_BleDisconnect`, `l2c_api.c` in ESP-IDF):

1. It marks the link as `LST_DISCONNECTING`.
2. It closes the GATT channel. From this moment `esp_ble_gatts_send_indicate` fails with "The connection not created", which the client sees as `busy -12`.
3. It sends the HCI Disconnect command to the controller.
4. It waits for the controller's Disconnection Complete event.

In the failing case the event never arrives. Thus:

- No `ESP_GATTS_DISCONNECT_EVT` reaches the firmware, so `peer_connected` stays true and `status` reports `conn=yes`.
- The HID library sends no disconnect event, so advertising does not start again.
- The link state stays `LST_DISCONNECTING` for as long as the board has power.

The stack log of a failing switch (warning level):

```text
hci cmd send: disconnect: hdl 0x0, rsn:0x13
(no "hcif disc complete: hdl 0x0" follows; 40 s later the client gives up)
```

The stack log of a good switch:

```text
hci cmd send: disconnect: hdl 0x0, rsn:0x13
hcif disc complete: hdl 0x0, rsn 0x16 dev_find 1      (91 ms later)
```

The stack reports no command timeout, so the controller accepted the command. A controller must always end a drop with the event: either the phone acknowledges, or the link's supervision timer (1 s to 4 s on this link) runs out. No event at all means the controller did not run that procedure.

## What was ruled out

| Idea | Test | Result |
| --- | --- | --- |
| The HID library missed the disconnect callbacks (three GATT services share one link) | The fix that forwards all three callbacks of a leaving link is in the firmware | Correct fix for another fault. This fault stays. |
| An unanswered command blocks the HCI command queue | Stack log at warning level | No command timeout. Classic Bluetooth commands sent after the drop are answered. |
| The drop collides with the wake-up of the sound link from sniff mode | The first failing log showed `unsniff` 8 ms before the drop. A test build dropped the keyboard link first and closed the sound links only after the disconnect event | Fails in the same way, with the drop command alone in the log. |
| Sniff mode on the sound link is the trigger | 30 s idle run. Sniff mode starts 8 s after the link goes idle | Works with the link in sniff mode. |
| The controller's modem sleep misses a wake-up | Build with `CONFIG_BTDM_CTRL_MODEM_SLEEP=n`, 7 minute run | Fails in the same way. |
| The link was already dead | Key presses during the idle time | 21 of 21 arrived. |
| Reconnect attempts of the other phone during the idle time | Stack and firmware log | None. The board does not advertise while a host is connected. |

## Ideas not tested yet

In the order of the best value for the time:

1. **What the iPhone does after some minutes.** The iPhone locks its screen in that time. Test: keep the iPhone awake for the 7 minutes, and separately lock it by hand before a 30 s run.
2. **The exact idle time.** Runs at 60 s, 120 s and 240 s. A sharp limit points to a timer (a private address change, an encryption key refresh, a connection parameter update); a soft one points to sleep or clock drift.
3. **Connection parameters at the moment of the drop.** The link runs with a slave latency of 4. Test: ask for latency 0 before the drop, then drop.
4. **Android as the idle host.** Only one run was made. Three or more runs show whether the fault needs an iPhone.
5. **A newer ESP-IDF.** The controller is a binary from Espressif. Search the ESP-IDF issue list for a lost Disconnection Complete in dual mode before any long work.

## A guard that helps in each case

Whatever the cause, the firmware can stop the state from lasting. It is not written yet.

- When `use`, `unpair` or `forget` asks for a drop, start a timer of about 5 s.
- The disconnect event stops the timer.
- If the timer runs out, the board reports `evt stuck` and recovers. The only recovery that is sure is a restart of the board (`esp_restart`), with the chosen host stored first so that the board comes back to the right phone. A lighter recovery (a second disconnect call, or a restart of only the controller) needs a bench test first, because `L2CA_BleDisconnect` does nothing for a link that is already in `LST_DISCONNECTING`.
- The client turns `evt stuck` into one clear error, and after the restart it can try the `use` command again.

## How to get the stack log

The release firmware has all logs off, because the serial port carries the airhand protocol. For a debug build:

1. In `firmware/sdkconfig.defaults`, change `CONFIG_LOG_DEFAULT_LEVEL_NONE=y` to `CONFIG_LOG_DEFAULT_LEVEL_WARN=y` and remove `CONFIG_BT_STACK_NO_LOG=y`.
2. In `firmware/main/main.c`, send each log line as an event:

   ```c
   static int log_fwd(const char *fmt, va_list ap)
   {
   	char b[160];
   	int n = vsnprintf(b, sizeof(b), fmt, ap);

   	for (char *c = b; *c; c++) {
   		if (*c == '\n' || *c == '\r') {
   			*c = ' ';
   		}
   	}
   	uart_say("evt log %s", b);
   	return n;
   }
   ```

   and call `esp_log_set_vprintf(log_fwd);` as the first line of `app_main`.
3. Delete `firmware/sdkconfig`, so that the build reads the defaults again, and build.
4. On the client, print each line that `Dongle._on_line` receives and that contains `evt`.

Do not release such a build: at warning level the stack prints some lines for each connection, and a client older than this change does not expect them.

## The test run

1. `use` the iPhone and wait until it is connected.
2. For 7 minutes, send one `key shift` each 20 seconds and read the audio status. Each must succeed.
3. `use` the Android phone with a wait of 40 s.
4. Pass: the phone connects. Fail: `HostUnavailable`, and the next key command gives `busy -12`.

One run takes 8 minutes. A fix counts as proven after three passes of this run and three passes in the other direction.
