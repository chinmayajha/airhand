# Open fault: the board stays on a host that it dropped

Status: **open**. The cause is not known. This record holds everything that is known, so that the work can continue later without a new investigation. A guard that restarts the board out of the stuck state is in firmware 0.2.2 and later (see "The guard"). On the bench it fired in about half of the switches away from the iPhone, and the board recovered each time (see "Runs with two phones").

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

Firmware with the guard restarts by itself, comes back on the host that the client chose, and `Dongle.use` waits through the restart.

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

## The guard

Whatever the cause, the firmware stops the state from lasting. Code: `watch_drop` and `drop_stuck` in `firmware/main/bt_hid.c`. Client: `Dongle._recover_restart` in `src/airhand/_dongle.py`.

### What it does

1. Before the board asks the controller to drop the connected host (`use`, `pair`, `forget`, `unpair`), it starts a timer. A second request while that drop is in progress keeps the first deadline.
2. The disconnect event of that link stops the guard.
3. When the timer ends first, the board sends `evt stuck restart=yes`, keeps the chosen host and the pairing state in RTC memory, waits until the UART has sent the event, and restarts (`esp_restart`). From the event to the restart it holds the serial link, so no audio frame starts that the restart cuts.
4. At boot the board reads the note (only after a software restart, and only with its magic number), chooses the same host again and gives `boot=guard` in `status`.
5. The client sees the event, waits until the board answers again, sets the mode again (the board forgot it), and goes on. The boot ROM sends bytes at another baud rate, and these can look like the start of an audio frame that hides the next replies. When the board does not answer in `RESTART_WAIT_S`, the client opens the port again once. When the board does not answer after that either, the client raises `DongleLost`. When another host is connected, `use()` waits at least `GUARD_WAIT_S` (40 s), because the timer can run 35 s, and after a restart it gives the chosen host its full `wait_s` again.
6. `Dongle.restarts` counts the guard restarts. When the chosen host does not connect after a restart, `use()` raises `HostUnavailable` with the reason `restarted`. When the board sends `evt stuck restart=no`, `use()` and `pair()` raise `HostUnavailable` with the reason `stuck` at once: only a restart by a person ends that state. Until then the board answers `use <addr>` and `use new` with `err stuck`, which the client also raises as `HostUnavailable` with the reason `stuck`.

### How it can go wrong, and what stops it

| Risk | What stops it |
| --- | --- |
| It fires on a drop that is slow but healthy. | A controller ends a drop by the link's supervision timeout at the latest, because a host that does not answer lets that timer run out. The guard waits for that timeout plus 3 s, and at least 5 s. The board reads the timeout from the connect event and from each parameter update. With no value it takes 32 s, the largest timeout LE allows. |
| A late timer acts on a new link. | The disconnect event clears the drop that the timer watches and stops the timer. The timer acts only while a drop is set and its deadline has passed, so a timer callback that waited for the lock while a later drop started does nothing. A new link that gets the same connection id is not touched. |
| It loops: restart, stuck, restart. | Only a drop that the client asked for starts the timer. Boot asks for no drop, and the drop of a host that the board turns away (the reject path in `ble_gatts_cb`) has no guard, so a host that connects again and again cannot make the board restart. A stuck drop within 60 s after a guard restart gives `evt stuck restart=no` and no restart: the known fault needs minutes on one host, so a second stuck drop that soon is a different fault, and a restart would not help. |
| The host does not see what happened. | `evt stuck` goes out before the restart (the UART is flushed first), and `status` gives `boot=guard` after it. A client that missed the event can still read `boot`. |
| The restart loses state. | The board forgets the mode, `audio rx`, the microphone ring and the results of earlier requests. The client sets the mode again. An open audio stream ends with `BoardRestarted`, and a request in progress raises `BoardRestarted` and is not sent again. |
| Bond changes of `forget` and `unpair` are lost. | The stack writes them to flash in the moment after the command, and the guard waits at least 5 s. |

### Is a restart the right recovery?

A restart also drops the Classic sound links, and after a restart those come back late, or the phone does not hear the board for some time (see [audio-after-restart.md](audio-after-restart.md)). Thus the question is whether the guard trades a stuck keyboard for a deaf headset.

The guard is kept, for these reasons:

1. The guard fires only during a host switch, a pairing, or a `forget` or `unpair` of the connected host. In each case the board drops the sound links of the old host anyway (`bt_audio_set_chosen`, `bt_audio_forget`, `bt_audio_unpair`). The restart takes nothing that the command did not already take.
2. The new host must open its sound links from the start in both cases. The restart adds only the restart itself (about 2 s) before the keyboard link of the new host.
3. In the measured runs, the slow sound links came after a restart of a board that the phone held at the time. The phone held old links that the restart cut. During a host switch the new host held no link to the board, so it has no old link to let go. In the run with two phones, an assistant session on the iPhone worked after each of the two guard restarts, so the deaf voice channel did not come to a phone that held no link.
4. Without the guard the board stays stuck until a person restarts it. That is also a restart, after a longer time, and it needs a person.

The other recoveries are not proven either: a second disconnect call does nothing on a link that is already in `LST_DISCONNECTING`, and a restart of only the controller needs the whole stack to stop and start, which is more code and is not tested. If a bench test shows that the controller alone can recover, that can replace the restart.

### The test run for the guard

1. Flash the firmware. Read `status`: `boot=power`.
2. Make the run in "The test run" below. Pass: `use` of the Android phone returns within 40 s, the client log has a warning that the board restarted, `status` gives `boot=guard`, and the next key command works.
3. Right after step 2, run one assistant session on the new host, as in step 4 of the test run in [audio-after-restart.md](audio-after-restart.md). Pass: the assistant answers. Fail: the restart left the new host with a deaf voice channel; then weigh the restart again.
4. Ten host switches on links that are seconds old. Pass: each works, and `uptime_s` grows across all ten (no restart).

### The first run of the guard on a board (2026-12-13)

One run, with an iPhone connected for 16 minutes and the second paired host out of range.

1. `use` of the absent host: the iPhone did not leave. The guard restarted the board after about 25 s. `status` then gave `boot=guard`, and `Dongle.use` raised `HostUnavailable` with the restart in its text, 40 s after the call. `Dongle.restarts` was 1.
2. `use` of the iPhone, and then `use any`: the board gave `evt ready adv=on`. The iPhone did not connect in 3 minutes, and the board showed no connect event.
3. A restart of the board by its reset line (`boot=power`): the same.
4. A restart of the iPhone, with its Bluetooth settings open afterwards: Bluetooth was on, both rows of the board showed "Not Connected", and the board showed no connect event in 40 s.

So the guard does its work for the board: the client gets an answer and the board accepts commands again. It does not bring the iPhone back. After this fault the iPhone makes no connect attempt, and a restart of the iPhone does not change that. Not known: whether a tap on the board's row in the Bluetooth settings connects it, or the phone must forget the board and pair again. In the minute after the guard restart the board had the absent host as its chosen host, so it turned the iPhone away each time the iPhone came back; whether that is what stops the iPhone is not known either.

### What brings the iPhone back (2026-12-13)

The iPhone's own Bluetooth log showed the cause of step 2. The iPhone saw the advert of the board (`airhand HID`) and made no connect attempt: after the board refused it, the iPhone stopped its automatic connect to the board's HID side.

One tap on the **airhand HID** row in Settings > Bluetooth connected it. The media link and the hands-free link followed with no other action. The phone did not have to forget the board.

### Runs with two phones (2026-12-14)

22 switches between an iPhone and an Android phone, with `use` and the address of the other phone each time: 14 on firmware 0.2.2 and 8 on firmware 0.2.3.

- Each switch ended with the HID link on the phone that was asked for: 1 s to 14 s.
- The guard restarted the board in some switches away from the iPhone: 2 of 4 in the run on firmware 0.2.3. Each time the board came back and the switch ended as asked. No switch needed a person.
- The Android phone brought up both sound links in 1 s to 10 s after its HID link.
- The iPhone brought up its hands-free link in 2 s to 31 s. Its media link came up in 5 s to 52 s, and in 2 of 4 switches of the last run it was not up after 70 s. A client that needs the iPhone's sound directly after a switch must wait for `a2dp` and `hfp` in `audio status`, with a time limit, because the media link can stay down. The `peer` field shows which host holds the links.
- After the two guard restarts of the last run, an assistant session on the iPhone worked: the board got the question and the answer.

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
