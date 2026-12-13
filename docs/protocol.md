# Serial protocol

The ESP32 dongle exposes one USB serial port at **921600 baud (8N1)**. Leave `DTR` and `RTS` at their default open state (clearing `DTR` before `RTS` pulls `EN` low on ESP32-DevKitC and resets the board).

The link multiplexes two streams cleanly on the same UART:
1. **UTF-8 control lines** (`<id> <verb> [args]\n` / `<id> ok [data]\n` / `<id> err <reason>\n` / `evt ...\n`).
2. **Binary audio frames** prefixed with the UTF-8-disjoint sync bytes `0xFF 0xFE`.

Neither `0xFF` nor `0xFE` can ever appear in valid UTF-8 text, so control lines and audio frames never collide.

## Control lines

```
request:  <id> <verb> [args]\n
reply:    <id> ok [data]\n
          <id> err <reason>\n
```

- `<id>` is a decimal number of up to 10 digits. A request without an id gets a reply with id `0`.
- A request line can be up to 255 bytes. A longer line gets `err line too long`.
- The dongle also writes event lines (`evt connected`, `evt a2dp=streaming`, `evt hfp=audio rate=16000`). A client matches replies by `<id>` followed by `ok` or `err`.
- `evt stuck restart=yes` comes when the board asked the controller to drop the connected host (`use`, `pair`, `forget`, `unpair`) and the drop did not end within the link's supervision timeout plus 3 s (at least 5 s). The board then restarts by itself, keeps the chosen host and the pairing state, and gives `boot=guard` in `status` after the restart. It forgets the mode, `audio rx`, the queued microphone sound and the results of earlier requests, so a client sets the mode again. With `restart=no`, the stuck drop came within 60 s after such a restart: the board does not restart again, and no host can connect until a restart. Until then, `use <addr>` and `use new` reply `err stuck`.
- While `audio rx` is on, `evt rx_drop=<n>` gives the new count of audio blocks that the dongle could not send to the host, each time the count changes. With the `a2dp=` and `hfp=` events a client can tell silence (the link is up and the host plays nothing) from lost audio, with no `audio status` poll.

## Verbs

Positions are fractions of the screen from `0.0000` to `1.0000`, with `0 0` at the top left. Times are in milliseconds.

| Verb | Arguments | Does |
|---|---|---|
| `version` | | Replies `ok airhand <version> id=<chip id>`. The chip id is the ESP32's 12-hex-char Bluetooth MAC. |
| `tap` | `x y [button] [count]` | Moves the pointer, waits 100 ms, clicks `count` times (1 to 5, default 1), then waits 100 ms before the reply. `button` is `left` (default), `right` or `middle`. |
| `hold` | `x y ms [button]` | Moves the pointer, waits 100 ms, presses for `ms` (up to 10000), releases, then waits 100 ms before the reply. |
| `move` | `x y` | Moves the pointer with no button pressed. |
| `swipe` | `x1 y1 x2 y2 ms [hold_ms]` | Presses at the start, waits `hold_ms` (up to 10000), moves to the end in steps of 15 ms over `ms`, releases, then waits 100 ms before the reply. |
| `wheel` | `lines [pan]` | Turns the wheel by -127 to 127 detents each, one report per detent every 15 ms. Positive `lines` turn it up; positive `pan` turns it right. |
| `text` | a JSON string | Types it on a US layout. Only ASCII 32 to 126, `\n` and `\t`. |
| `key` | `[modifier+...]key` | Presses and releases a key or modifier combo (e.g. `enter`, `cmd+space`, `meta`). |
| `media` | name | Presses and releases a consumer key (`home`, `back`, `search`, `volup`, `voldown`, `mute`, `playpause`, `next`, `previous`, `stop`, `brightnessup`, `brightnessdown`). |
| `pointer` | `buttons x y` | Sends one raw absolute pointer report; `x` and `y` are 0 to 32767. `a` is a short form. |
| `mode` | `[touch\|pointer]` | Sets how `tap`, `hold`, `swipe` and `move` reach the host (`pointer` for iOS, `touch` for Android). With no argument, replies the current mode. |
| `reset` | | Releases every key/button, stops RX audio streaming, and clears the TX audio buffer. Send before closing. |
| `result` | `<id>` | Resends the reply to an earlier request (last 8 kept). |
| `status` | | Replies `ok conn=yes\|no sec=<level> interval_ms=<n> hid_init=<err> uptime_s=<n> boot=<cause> bt=starting\|on\|failed`. `boot` is why the board last started: `power` (power on, or the `EN` reset line, which the ESP32 cannot tell apart), `guard` (the board restarted after a stuck drop, see `evt stuck`), `software`, `crash`, `brownout` or `other`. `bt` is `starting` until Bluetooth is up, then `on`, or `failed`; while it is `starting`, `hosts` lists no host. Firmware before this field sends no `bt`. |
| `hosts` | | Replies `ok count=<n> use=<addr\|any> conn=<addr\|none>`. |
| `host` | `<index>` | Replies `ok addr=<addr> name=<name>`. |
| `use` | `<addr\|any>` | Restricts BLE HID and Classic audio connections to one paired host, or `any`. |
| `unpair` | | Forgets every paired BLE and Classic Bluetooth host. |
| `audio status` | | Replies `ok a2dp=idle\|connected\|streaming a2dp_rate=<hz> a2dp_ch=<1\|2> hfp=idle\|connected\|audio hfp_rate=<hz> rx=off\|auto\|a2dp\|hfp tx_ms=<ms> rx_drop=<n> tx_drop=<n> peer=<addr\|none> call=idle\|incoming\|outgoing\|active`. `tx_drop` counts the microphone frames that the transmit ring had no room for. The stack takes frames out of the ring before it can discard them, so `tx_drop=0` does not prove that the frames went out on the air (see [audio-after-restart.md](audio-after-restart.md)). |
| `audio rx` | `<off\|auto\|a2dp\|hfp>` | Starts or stops streaming phone audio back to the host as binary frames. A2DP media goes out as the phone's own SBC frames (44.1 or 48 kHz, at most 345 kbit/s, which 921600 baud carries; decoded PCM would not fit). HFP call audio goes out as mono PCM. |
| `audio sco` | `<on\|off>` | Opens or closes the HFP SCO voice channel to the connected phone. Replies `err not connected` if HFP is idle. |
| `audio tx clear` | | Discards queued outgoing HFP microphone PCM on the dongle. |
| `call assistant` | `<on\|off>` | Starts or stops the phone's voice assistant, as a headset button does. The phone then opens the voice channel itself. |
| `call dial` | `<number>` | Asks the phone to call the number (digits, `*`, `#`, `+`). |
| `call answer` | | Answers the incoming call. |
| `call end` | | Ends the active call or rejects the incoming one. |
| `call tones` | `<digits>` | Sends keypad tones (0-9, `*`, `#`, A-D) into the active call. Every `call` command replies `err not connected` if HFP is idle. |


### A byte lost on the wire

The serial link has no flow control, so a byte can be lost. Both readers handle that:

- A frame with a bad header or a bad checksum costs that frame only. The reader gives the bytes that it took for the frame back to its state machine, so a command line or a good frame inside them is found.
- After a broken frame, and after bytes that are not text, the reader accepts only a line that starts with an id and a verb (or `evt`) until the next good line or frame. Thus payload bytes never run as a command.
- A client that gets no reply asks `result <id>`. `err unknown id` says that the board has no result for that id: the line did not arrive, or it arrived with a damaged id. The Python client then sends a command that changes nothing when it runs two times (`status`, `audio status`, `audio rx`, `hosts`, `host`) one more time. It does not send an action again, because a line with a damaged id can still run.

## Binary audio frames

```
Byte 0:         0xFF (sync 0, invalid in UTF-8)
Byte 1:         0xFE (sync 1, invalid in UTF-8)
Byte 2:         chan (2 = HFP RX, 3 = HFP TX, 4 = A2DP RX as SBC frames; 1 was A2DP RX as PCM up to 0.2.1)
Byte 3:         meta (bits 0..3 = rate code, bit 4 = stereo flag)
Bytes 4..5:     uint16 little-endian payload length (0..1024)
Bytes 6..6+N-1: signed 16-bit little-endian PCM samples (chan 4: SBC frames)
Byte 6+N:       CRC-8/SMBUS (poly 0x07, init 0x00) over bytes 2..6+N-1
```

Rate codes (`meta & 0x0F`): `0=8000`, `1=16000`, `2=22050`, `3=24000`, `4=32000`, `5=44100`, `6=48000` Hz.

## HID reports

| ID | Report | Bytes |
|---|---|---|
| 1 | Keyboard | modifiers, reserved, 6 key codes |
| 2 | Relative mouse | buttons, dx, dy, wheel, pan |
| 3 | Consumer control | 16-bit usage |
| 4 | Absolute pointer | buttons, x (16 bits), y (16 bits), 0 to 32767 |
| 5 | Touch screen, one finger | tip switch + in range, contact id, x (16 bits), y (16 bits), contact count |
| 6 | Windows 8 feature (`0xFF0000C6`) | 1 byte (keeps Android mouse cursor alongside touch screen) |
