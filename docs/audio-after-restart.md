# Open fault: after a restart, the sound links come back late, or the phone does not hear the board

Status: **open**. The cause is not known. This record holds everything that is known, so that the work can continue later without a new investigation.

Found on firmware 0.2.2 (ESP-IDF v5.5.6, original ESP32, Bluedroid, dual mode). Firmware changes that came after the bench runs try to make the fault smaller. They are built, not flashed, and not proven. See "Changes made after the bench runs".

## What the user sees

The board restarts (the reset line, or power). Then:

1. The keyboard link (LE) comes back in a few seconds.
2. The sound links (hands-free and media, Classic Bluetooth) come back late, or not at all.
3. When the hands-free link comes back, the phone does not hear the board for some time. An assistant session opens its voice channel, the phone plays the start chime and the board records it, but the assistant never hears the speech that the client sends.

The same assistant sessions on a board that did not just restart work each time: the assistant answers the spoken question.

## What was measured

| Run | Result |
| --- | --- |
| Restart, then poll `audio status` | Hands-free and media came back after 9 s. |
| Restart, then poll `audio status` and `status` | After 75 s the sound links were still down: `audio status` gave `peer=none`, and `status` gave `conn=yes`. |
| Restart, the hands-free link came back, then assistant sessions for about 45 s | Each session: the voice channel opened, the board recorded the start chime, the client sent speech with `play()`, `tx_drop` stayed 0. The phone sent digital silence back and closed the voice channel after about 13 s. The assistant did not answer. |
| The same sessions on a board that did not just restart | The assistant answered each time. |

Not known yet:

- Whether time alone heals the deaf voice channel, or the next open of the serial port does.
- Whether media was up during the deaf sessions.
- How long the voice channel stays deaf. The 45 s is the length of the run, not a measured limit.

## Opening the serial port: can it restart the board?

The reading of every bench result depends on this, because a run that opens the port may start on a board that just restarted.

The DevKitC reset circuit pulls `EN` low (a restart) only while `RTS` is on and `DTR` is off. `DTR` on with `RTS` off holds `IO0` low (the download mode strap) and does not restart the board. Both on, or both off, do nothing.

What the code does:

1. `_open_serial` (`src/airhand/_dongle.py:182`) calls `Serial(port, ...)` and does not set `dtr` or `rts`.
2. On macOS and Linux, pyserial opens the device (`serialposix.py`, `Serial.open`), and the kernel turns on `DTR` and `RTS` as it opens a terminal device. Then pyserial turns on `DTR` and then `RTS` (`_update_dtr_state`, `_update_rts_state`). Both lines are already on, so these two calls change nothing. pyserial does not clear `HUPCL`.
3. On Windows, pyserial writes `DTR` and `RTS` in one `SetCommState` call (`serialwin32.py`, `_reconfigure_port`).
4. `Dongle.close` (`_dongle.py:445`) sends the `reset` command first. `reset` releases keys and buttons, stops `audio rx` and empties the microphone ring. It does not restart the board. Then the port closes. Because `HUPCL` is set, the kernel turns off `DTR` and `RTS` on close.
5. The package closes and opens the port again only after a link error (`_request`, `_dongle.py:543`), or when the caller closes the `Dongle` and makes a new one. A new process for each bench run does the same.

What the code cannot tell: the order in which the USB-serial driver changes the two lines on open and on close. If a driver turns off `DTR` before `RTS` on close, or turns on `RTS` before `DTR` on open, the board sees "`RTS` on, `DTR` off" for a moment, and the capacitor on `EN` decides if that restarts the board. An earlier bench run (commit 26bb9f8) saw `uptime_s` go from 2 to 3 across two opens on macOS with one board. That is one sample on one driver, not a proof.

The witness for each run: read `status` at the start of each run. `uptime_s` gives the time since the last restart, and from firmware with the host-drop guard `boot` gives its cause. A run whose `uptime_s` is smaller than the time since the last run started on a board that restarted.

## What happens inside

### The board pages the phone after a restart

- The board does not page the phone for sound by itself. When the keyboard link is encrypted (`ESP_GAP_BLE_AUTH_CMPL_EVT`, `firmware/main/bt_hid.c:321`), `bt_audio_follow` (`firmware/main/bt_audio.c:554`) pages the phone for media and hands-free (`follow_connect`, `bt_audio.c:210`).
- After a restart, the phone can still hold the Classic link from before the restart, until its supervision timeout ends that link. The Bluetooth specification sets 20 s as the default. While the phone holds the old link, it refuses the board's page.
- Up to commit 6e42980 the board paged four times, 3 s apart after each failure. Each page takes up to 5.12 s (the page timeout). When the phone refuses at once, the four tries end in about 10 s, before the phone lets the old link go. After that nothing pages the phone again until the keyboard link encrypts again. This explains "still down after 75 s" when the phone does not page the board itself.
- When the phone does not refuse at once, each page runs to the page timeout. Four pages with the retry delay take about 30 s. Together with the 9 s to the hands-free link, that is close to the 45 s of deaf sessions. See hypothesis H1.

### The send path of the voice channel

1. The client sends microphone PCM as frames on channel 3. `uart_link.c` (`on_frame`) gives each frame to `bt_audio_push_tx` (`bt_audio.c:679`), which puts it in a ring of 32 KB, about 1 s at 16 kHz. When the ring is full, the frame is lost and `tx_drop` goes up (`bt_audio.c:686`).
2. Each received voice packet calls `hf_incoming_cb`, which calls `esp_hf_client_outgoing_data_ready()` (`bt_audio.c:373`).
3. The stack then calls `hf_outgoing_cb` (`bt_audio.c:376`) again and again (`bta_hf_client_sco_event` in ESP-IDF `bta_hf_client_sco.c`). Each call takes one packet of PCM from the ring, or fills silence when the ring is empty or a clear of the ring is in progress (`hf_outgoing_cb`). The stack encodes it (mSBC) and gives it to `BTM_WriteScoData`.
4. `BTM_WriteScoData` (ESP-IDF `stack/btm/btm_sco.c`) queues the packet. When its queue holds 30 packets, it discards the packet. The queue empties only when the controller returns credits for sent packets.

Thus `tx_drop` = 0 tells only this: for speech longer than about 1 s, something took the PCM out of the ring. Step 3 takes PCM out before step 4 can discard it. So a send path that stops after the ring (step 4 or the controller) still empties the ring at the rate of the received packets, and `tx_drop` stays 0. The bench result does not tell "the board did not send" from "the phone did not use what it received".

Also counted nowhere: frames that the UART or the CRC check lose before the ring (`frame.c`).

### The data path setting

`sdkconfig` has `CONFIG_BTDM_CTRL_BR_EDR_SCO_DATA_PATH_PCM=y`, so the controller starts with the voice data on the PCM pins. `btc_hf_client_init` (ESP-IDF `btc_hf_client.c`) changes it to HCI at init. Boot always runs that init, and the board recorded the start chime over HCI, so the HCI path was live in both directions. This setting is not a cause.

## Hypotheses

In the order of how well the facts support them. None is proven.

**H1. The board's retry pages take radio time from the voice channel.** After a restart, the follow retries run for tens of seconds while the phone refuses or ignores the pages (`follow_failed`, `bt_audio.c:254`, and `follow_retry`, `bt_audio.c:234`). A page needs the radio. If the controller gives the page some of the slots in which it must send on the voice link, the phone receives empty packets and hears nothing, while the board still receives. On a board that did not restart, no retry pages run. This fits: receive works, send is silent, the fault ends after some tens of seconds. The fault would last as long as the media link stays down.

**H2. The phone does not send its microphone route to a headset that just connected.** The phone opens the voice channel and plays the chime into it, but its assistant listens to another microphone for some time after the headset connects. Nothing in the firmware can show this. A call (`dial`) in place of the assistant, at the same time after a restart, tells H1 and H2 apart only partly. The packet counts below tell them apart.

**H3. The board is the leader of the Classic link after a restart.** After a restart the board pages the phone (`follow_connect`, `bt_audio.c:227` and `:230`), so the board leads the link unless the phone asks for a role switch. When the phone connects first, the phone leads. A different role changes how the controller schedules the voice link with the keyboard link and media. But a role stays for the life of the link, and later sessions on the same link worked. If H3 is the cause, the role changed during the run, or the later sessions ran on a new link.

**H4. Credits for sent voice packets are lost.** If the controller stopped returning credits, `BTM_WriteScoData` would discard each packet (`btm_sco.c`). The credit count starts again at each stack start, so a restart gives full credits. This does not fit a fault that comes after a restart. It is in the list because the packet counts test it at no extra cost.

**H5. Old microphone sound went out first.** The ring was not emptied between voice channels, so speech that a closed channel did not send went out first in the next channel. This would put old speech before new speech, not silence. Fixed in commit 24f8f25.

What the voice channel send path does not have: state that only a path after boot sets. The data callbacks are registered before `esp_hf_client_init` (`bt_audio.c:514`) and again at each voice channel (`bt_audio.c:445`). `btc_hf_client_init` does not clear them. The ring is made at init. The mSBC encoder starts again at each voice channel (`bta_hf_client_sco_co_open`). No boot-only defect was found in the firmware's own code.

## Changes made after the bench runs

All are built, not flashed, and not proven.

| Commit | Change | Which part it is for |
| --- | --- | --- |
| 6e42980 | The board pages the phone again for 45 s after the keyboard link encrypts, not four times. A retry waits while a voice channel is open. | "Not at all" (the retries gave up too early), and H1 (no page during a voice channel). |
| 24f8f25 | The board empties the microphone ring when a voice channel opens. | H5. |
| 8db310a | The empty of the microphone ring and the stack's reads of it take turns, so an empty that comes during a read removes all old sound. | H5. |
| 4ced3d7 | The first page after the keyboard link encrypts also waits while a voice channel is open. A change of the chosen host stops the pages to the old host. | H1. |

If H1 is the cause and the phone keeps the media link down, 6e42980 makes the pages run for longer. The wait during a voice channel is there to stop that from making the deaf time longer.

## What to try next

In the order of the best value for the time:

1. **Is it the open of the serial port?** Read `status` at the start of each run, as in "The test run", step 1. If `uptime_s` shows a restart that nobody asked for, read all earlier bench results again.
2. **Packet counts on the voice channel.** A debug build that reads `esp_hf_client_pkt_stat_nums_get(sync_conn_handle)` at the end of each voice channel gives `tx_total` (packets the stack gave to the controller) and `tx_discarded` (packets it discarded). The handle is `param->audio_stat.sync_conn_handle` in the audio state event, and the counts arrive in `ESP_HF_CLIENT_PKT_STAT_NUMS_GET_EVT`. Send them as an `evt` line. `tx_total` that grows as fast as `rx_total` and `tx_discarded` 0 during a deaf session moves the fault to the controller or the phone (H1, H2). `tx_discarded` near `tx_total` points to H4.
3. **The media link during the deaf sessions.** Log `a2dp=` from `audio status` each second. Deaf sessions only while media is down point to H1.
4. **`tx_ms` during `play()`.** Poll `audio status` during the speech. `tx_ms` that stays near 90 shows the ring empties as fast as the client fills it.
5. **Wait first.** Restart, wait 90 s, then run the sessions. If they work, time heals it. Then compare with the same run where the client closes and opens the port at 60 s.
6. **The role.** A debug build can log `BTM_GetRole` for the phone's address at each voice channel.

## The test run

1. Read `status` and keep `uptime_s` and `boot`.
2. Restart the board with the reset line (press `EN`, or `airhand setup --force` with the same firmware).
3. For 90 s, read `audio status` and `status` each second. Keep the time when `hfp` and `a2dp` leave `idle`.
4. When `hfp` is `connected`, run one assistant session each 10 s: `assistant()`, wait until `hfp` is `audio`, `play()` a short question of about 2 s, record the reply with `record()`.
5. Pass: each session gets a spoken answer, and both sound links are up within 30 s. Fail: a session with no answer, or a sound link still `idle` after 45 s.

One run takes about 3 minutes. Make three runs before and three after a change.
