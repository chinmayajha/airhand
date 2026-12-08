# airhand

Drive any phone, tablet, computer or TV over Bluetooth (**touch, pointer, keyboard, media keys and two-way audio**) from Python, through a single ESP32 board over USB. Nothing is installed on the target device.

```
your computer ──USB serial (921600)──▶ ESP32 ──BLE HID────────────▶ touch / pointer / keyboard / media
                                         ├── Classic A2DP Sink ◀── phone audio output (music, TTS, app sound)
                                         └── Classic HFP HF   ◀──▶ phone call / headset microphone audio
```

## Hardware

- An original dual-mode **ESP32** board (Bluetooth Classic + BLE):
  - Recommended: **ESP32-DevKitC-VE** (`ESP32-WROVER-E`, 8 MB PSRAM, CP2102N USB-UART bridge).
  - Also works on `ESP32-WROOM-32E` (PSRAM is used automatically when present and ignored when absent).
  - Do **not** use BLE-only chips (`ESP32-S3`, `C3`, `C6`, `H2`): they lack Classic Bluetooth (A2DP/HFP).
- A **data-capable** Micro-USB cable.

## Quick start

1. **Set up the ESP32.** Plug it in and flash it over USB. You need no button presses, and paired phones stay paired across updates:

   ```sh
   pip install airhand
   airhand setup
   ```

2. **Pair your phone.** Open Bluetooth settings on your iPhone or Android phone and select **airhand HID 9C7CD2** (keyboard, pointer and touch), then **airhand audio 9C7CD2** (no passkey needed). Each board adds its own code to both names: the last six characters of the id that `airhand list` prints, so you can tell boards apart. After that the board reconnects audio by itself whenever the phone connects.

   - **iPhone / iPad:** turn on *Settings → Accessibility → Touch → AssistiveTouch* for the pointer.
   - **Android:** open `Dongle(touch=True)` for direct screen touches; no phone settings needed.

3. **Send input and audio from Python:**

   ```python
   from airhand import Dongle

   with Dongle(touch=True) as dongle:
       # HID control
       dongle.media("home")
       dongle.tap(0.5, 0.3)
       dongle.type_text("hello\n")
       dongle.swipe((0.5, 0.8), (0.5, 0.3), ms=400)

       # Capture audio played by the phone (A2DP media or HFP call audio)
       clip = dongle.record(seconds=3.0)
       clip.save("phone_output.wav")

       # Inject audio into the phone's Bluetooth microphone (HFP SCO)
       dongle.play("prompt.wav")
   ```

## Audio notes

- **Phone → Mac (`record` / `stream_audio`):** captures A2DP media (app sound) as the phone sent it, 44.1 or 48 kHz stereo: the board forwards the phone's SBC frames and the package decodes them. HFP call audio arrives as 16 kHz wideband (mSBC) or 8 kHz (CVSD) mono. If the phone stays silent, `record()` returns an empty `AudioClip`; any ring-buffer or queue drops are counted in `clip.dropped` and `audio_status()`. `stream_audio()` gives an `AudioStream`: iterate it for the blocks, and call its `close()` from another thread to end the iteration. The `with` block then stops the board's audio. `Dongle.close()` also ends the stream, and a closed `Dongle` never opens the port again.
- **Mac → Phone mic (`play`):** accepts a `.wav` path, WAV bytes, `AudioClip`, or raw 16-bit PCM bytes, automatically resamples to the negotiated HFP rate (16 kHz or 8 kHz mono), opens SCO if needed (restoring it afterwards), and streams paced in real time into the phone's Bluetooth headset microphone.
- **App routing:** phones route their microphone to a Bluetooth headset only for apps that request Bluetooth audio (calls, VoIP, voice assistants, and apps using `AVAudioSession` Bluetooth HFP / Android `setCommunicationDevice`).
- **Calls and the assistant:** `assistant()` starts the phone's voice assistant as a headset button does, and the phone then opens its microphone to the board, which a board-opened voice channel (`sco`) does not make it do. `dial(number)`, `answer()`, `hang_up()` and `tones(digits)` control a call with no touch on the screen; `audio_status()["call"]` is `idle`, `incoming`, `outgoing` or `active`.
- **Simultaneous HID + audio:** control lines and `0xFF 0xFE` binary audio frames are multiplexed on the same USB serial link, so `tap()`, `key()`, and `swipe()` continue working while recording or playing audio.

## Finding the board

`airhand list` shows each plugged-in ESP32 board and the firmware it runs. A board is found by its USB-UART bridge: CP210x, CH340, CH9102 or CH343. With one board, `Dongle()` and `airhand setup` need no arguments. With several, give `serial=` (the USB serial number that `airhand list` shows) or `port=`. `serial_numbers()` and `port_of()` read the OS port list and never open a port.

## CLI

```sh
airhand list
airhand setup [--port /dev/cu.usbserial-1130] [--firmware path/to/firmware.zip] [--force]
airhand hosts
airhand use "Pat's iPhone"    # let only this paired host connect (name or address as hosts shows it), or "any"
airhand pair                  # pair one more host while a paired one is in range
airhand forget "Pat's iPhone" # unpair one host
airhand audio status
airhand audio record out.wav --seconds 5
airhand audio play prompt.wav
```

## Build the firmware from source

Requires [ESP-IDF v5.5](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32/get-started/):

```sh
cd firmware
idf.py build
idf.py size
```

Package and flash locally:

```sh
python3 -c '
import zipfile
with zipfile.ZipFile("firmware.zip", "w", zipfile.ZIP_DEFLATED) as zf:
    zf.write("firmware/build/bootloader/bootloader.bin", "bootloader.bin")
    zf.write("firmware/build/partition_table/partition-table.bin", "partition-table.bin")
    zf.write("firmware/build/airhand.bin", "airhand.bin")
'
airhand setup --firmware firmware.zip
```

## Tests

The protocol core (`firmware/main/proto.c`) and binary framing (`firmware/main/frame.c`) have no ESP-IDF dependency. The test suite compiles them natively with `cc` and drives them over a pseudo-terminal through the Python `Dongle` client:

```sh
pytest
```

## License

Apache-2.0. See [LICENSE](LICENSE).
