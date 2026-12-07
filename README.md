# airhand

Drive any phone, tablet, computer or TV over Bluetooth — **touch, pointer, keyboard, media keys, and bidirectional audio** — from Python, through a single ESP32 board over USB. Nothing is installed on the target device.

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

1. **Flash the ESP32** (hands-free over USB via `esptool`; no button presses, and paired phones stay paired across updates):

   ```sh
   pip install "airhand[update]"
   airhand update --port /dev/cu.usbserial-1130   # or omit --port if USB product string is programmed to "airhand"
   ```

2. **Pair your phone.** Open Bluetooth settings on your iPhone or Android phone and select **airhand** (no passkey needed).

   - **iPhone / iPad:** turn on *Settings → Accessibility → Touch → AssistiveTouch* for the pointer.
   - **Android:** open `Dongle(touch=True)` for direct screen touches; no phone settings needed.

3. **Send input and audio from Python:**

   ```python
   from airhand import Dongle

   with Dongle(touch=True) as dongle:
       # HID control (unchanged from v0.1)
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

- **Phone → Mac (`record` / `stream_audio`):** captures decoded mono PCM from A2DP Sink (media/app sound, downmixed 2:1 to mono 22.05/24 kHz so 921600 baud never overflows) or HFP Hands-Free (16 kHz wideband mSBC / 8 kHz CVSD call audio). If the phone stays silent, `record()` returns an empty `AudioClip`; any ring-buffer or queue drops are counted in `clip.dropped` and `audio_status()`.
- **Mac → Phone mic (`play`):** accepts a `.wav` path, WAV bytes, `AudioClip`, or raw 16-bit PCM bytes, automatically resamples to the negotiated HFP rate (16 kHz or 8 kHz mono), opens SCO if needed (restoring it afterwards), and streams paced in real time into the phone's Bluetooth headset microphone.
- **Discovery safety:** `serial_numbers()` only lists USB devices whose product string is `airhand` and never opens or writes to unrelated serial ports. For stock ESP32 boards (CP2102N/CH340/FTDI), pass `port=` or `serial=` (the USB serial number), or program the CP2102N product string to `airhand` once.
- **App routing:** phones route their microphone to a Bluetooth headset only for apps that request Bluetooth audio (calls, VoIP, voice assistants, and apps using `AVAudioSession` Bluetooth HFP / Android `setCommunicationDevice`).
- **Simultaneous HID + audio:** control lines and `0xFF 0xFE` binary audio frames are multiplexed on the same USB serial link, so `tap()`, `key()`, and `swipe()` continue working while recording or playing audio.

## CLI

```sh
airhand update [--port /dev/cu.SLAB_USBtoUART] [--firmware path/to/firmware.zip]
airhand hosts
airhand use "iPhone"          # restrict BLE HID to one paired host, or "any"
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
airhand update --firmware firmware.zip
```

## Tests

The protocol core (`firmware/main/proto.c`) and binary framing (`firmware/main/frame.c`) have no ESP-IDF dependency. The test suite compiles them natively with `cc` and drives them over a pseudo-terminal through the Python `Dongle` client:

```sh
pytest
```

## License

Apache-2.0. See [LICENSE](LICENSE).
