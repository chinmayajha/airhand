import argparse
import sys

from airhand._dongle import AirhandError, Dongle, Host
from airhand._update import update


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "update":
            return _run_update(args)
        if args.command in {"hosts", "use"}:
            return _run_hosts(args)
        return _run_audio(args)
    except (AirhandError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airhand")
    commands = parser.add_subparsers(dest="command", required=True)

    install = _subparser(commands, "update", "flash airhand ESP32 firmware over USB")
    install.add_argument("--firmware", help="a firmware.zip bundle or airhand.bin to flash instead")
    install.add_argument("--force", action="store_true", help="flash even if already on this version")

    _subparser(commands, "hosts", "list the paired hosts and which one is connected")

    choose = _subparser(commands, "use", "let only one paired host connect, or 'any' to let them all")
    choose.add_argument("host", help="the host's name or address, or 'any'")

    audio = commands.add_parser("audio", help="Bluetooth audio tools (status, record, play)")
    sub = audio.add_subparsers(dest="audio_cmd", required=True)
    _subparser(sub, "status", "show A2DP and HFP connection status")
    rec = _subparser(sub, "record", "record audio from the phone to a WAV file")
    rec.add_argument("output", help="path to output WAV file")
    rec.add_argument("--seconds", type=float, default=5.0, help="recording duration in seconds")
    rec.add_argument("--source", default="auto", choices=("auto", "a2dp", "hfp"))
    rec.add_argument("--stereo", action="store_true", help="capture stereo A2DP (needs fast UART)")
    play = _subparser(sub, "play", "play a WAV file into the phone's Bluetooth mic via HFP")
    play.add_argument("input", help="path to input 16-bit PCM WAV file")
    return parser


def _subparser(subparsers, name: str, help_text: str) -> argparse.ArgumentParser:
    sub = subparsers.add_parser(name, help=help_text)
    sub.add_argument("--serial", help="the dongle's chip ID or USB serial number")
    sub.add_argument("--port", help="the dongle's serial port, e.g. /dev/cu.SLAB_USBtoUART")
    return sub


def _show(sent: int, total: int) -> None:
    pct = sent * 100 // total if total else 100
    print(f"\rFlashing {pct}%", end="", flush=True)


def _run_update(args: argparse.Namespace) -> int:
    identity = update(args.serial, port=args.port, firmware=args.firmware, force=args.force, progress=_show)
    print(f"\r{identity}")
    return 0


def _format_host(host: Host) -> str:
    marks = ", ".join(m for m, on in (("connected", host.connected), ("chosen", host.chosen)) if on)
    label = f"{host.name} ({host.address})" if host.name else host.address
    return f"{label}  [{marks}]" if marks else label


def _run_hosts(args: argparse.Namespace) -> int:
    with Dongle(args.serial, port=args.port) as dongle:
        if args.command == "use":
            chosen = dongle.use(None if args.host == "any" else args.host)
            print(f"Connected to {chosen.name or chosen.address}" if chosen else "Any paired host may connect")
            return 0
        for host in dongle.hosts():
            print(_format_host(host))
        return 0


def _run_audio(args: argparse.Namespace) -> int:
    with Dongle(args.serial, port=args.port) as dongle:
        if args.audio_cmd == "status":
            st = dongle.audio_status()
            print(" ".join(f"{k}={v}" for k, v in st.items()))
            return 0
        if args.audio_cmd == "record":
            clip = dongle.record(args.seconds, source=args.source, stereo=args.stereo)
            clip.save(args.output)
            print(f"Saved {clip.duration_s:.2f}s ({clip.sample_rate} Hz, {clip.channels} ch) to {args.output}")
            return 0
        dongle.play(args.input)
        print(f"Played {args.input}")
        return 0
