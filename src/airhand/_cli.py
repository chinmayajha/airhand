import argparse
import sys

from airhand._dongle import AirhandError, Board, Dongle, DongleLost, Host, boards, no_board
from airhand._update import Probe, running_identity, shipped_version, update

_NAMES_HINT = 'select "airhand HID", then "airhand audio". Both names end with the last six characters of the board id.'


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "list":
            return _run_list()
        if args.command in {"setup", "update"}:
            return _run_setup(args)
        if args.command in {"hosts", "use", "pair", "forget"}:
            return _run_hosts(args)
        return _run_audio(args)
    except (AirhandError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airhand")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list", help="list the plugged-in ESP32 boards and the firmware each runs (opens each one)")

    install = _subparser(commands, "setup", "flash the airhand firmware onto an ESP32 over USB", aliases=["update"])
    install.add_argument("--firmware", help="a firmware.zip bundle or airhand.bin to flash instead")
    install.add_argument("--force", action="store_true", help="flash even if already on this version")

    _subparser(commands, "hosts", "list the paired hosts and which one is connected")

    choose = _subparser(commands, "use", "let only one paired host connect, or 'any' to let them all")
    choose.add_argument("host", help="the host's name or address, or 'any'")

    forget = _subparser(commands, "forget", "forget one paired host; the others stay paired")
    forget.add_argument("host", help="the host's name or address")

    _subparser(commands, "pair", "pair one more host: the paired ones stay out until it has paired")

    audio = commands.add_parser("audio", help="Bluetooth audio tools (status, record, play)")
    sub = audio.add_subparsers(dest="audio_cmd", required=True)
    _subparser(sub, "status", "show A2DP and HFP connection status")
    rec = _subparser(sub, "record", "record audio from the phone to a WAV file")
    rec.add_argument("output", help="path to output WAV file")
    rec.add_argument("--seconds", type=float, default=5.0, help="recording duration in seconds")
    rec.add_argument("--source", default="auto", choices=("auto", "a2dp", "hfp"))
    play = _subparser(sub, "play", "play a WAV file into the phone's Bluetooth mic via HFP")
    play.add_argument("input", help="path to input 16-bit PCM WAV file")
    return parser


def _subparser(subparsers, name: str, help_text: str, **kwargs) -> argparse.ArgumentParser:
    sub = subparsers.add_parser(name, help=help_text, **kwargs)
    sub.add_argument("--serial", help="the board's USB serial number, as airhand list shows it")
    sub.add_argument("--port", help="the board's serial port, e.g. /dev/cu.usbserial-1130")
    return sub


def _show(sent: int, total: int) -> None:
    pct = sent * 100 // total if total else 100
    print(f"\rFlashing {pct}%", end="\n" if sent >= total else "", flush=True)


def _run_setup(args: argparse.Namespace) -> int:
    print(update(args.serial, port=args.port, firmware=args.firmware, force=args.force, progress=_show))
    with Probe(args.serial, port=args.port) as dongle:
        if not dongle.hosts():
            print(f"Next: in the phone's Bluetooth settings {_NAMES_HINT}")
    return 0


def _run_list() -> int:
    found = boards()
    if not found:
        raise no_board()
    shipped = shipped_version()
    rows = [(board.port, board.serial or "-", board.bridge, _state(board, shipped, len(found) > 1)) for board in found]
    widths = [max(len(row[column]) for row in rows) for column in range(3)]
    for row in rows:
        print("  ".join([*(cell.ljust(width) for cell, width in zip(row[:3], widths, strict=True)), row[3]]))
    return 0


def _state(board: Board, shipped: str | None, several: bool) -> str:
    try:
        identity = running_identity(board.port)
    except DongleLost as exc:
        return str(exc)
    setup = "airhand setup" + (f" --port {board.port}" if several else "")
    if identity is None:
        return f"no airhand firmware; run {setup}"
    if shipped and identity.split()[1] != shipped:
        return f"{identity}; run {setup} for {shipped}"
    return identity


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
        if args.command == "forget":
            print(f"Forgot {_format_host(dongle.forget(args.host))}")
            return 0
        if args.command == "pair":
            print(f"In the new host's Bluetooth settings {_NAMES_HINT}")
            print(f"Paired {_format_host(dongle.pair())}")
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
            clip = dongle.record(args.seconds, source=args.source)
            clip.save(args.output)
            note = f" ({clip.dropped} dropped)" if clip.dropped else ""
            print(f"Saved {clip.duration_s:.2f}s ({clip.sample_rate} Hz, {clip.channels} ch){note} to {args.output}")
            return 0
        dongle.play(args.input)
        print(f"Played {args.input}")
        return 0
