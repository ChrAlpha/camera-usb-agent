#!/usr/bin/env python3
"""Drive and inspect a USB camera from an agent, with evidence for every camera operation.

  doctor                          read-only readiness report; never opens the camera
  info                            PTP DeviceInfo over libusb: operations and properties (no serial)
  gp detect|summary|config        gphoto2: detected cameras, summary, every setting with choices
  gp get KEY...                   read settings
  gp set KEY=VALUE...             write settings, then read each back in the same invocation
  gp preview [--seconds N]        short live-view stream: last frame and distinct-frame count
  gp capture [--target ram|card] [--label L] [--expect TAG=VALUE]...
                                  one shot; target pinned and verified; frame metadata checked
  gp trigger                      shutter only, to the card, no download; check the file with gp ls
  gp ls [FOLDER]                  storage folders, or the files in one folder
  gp download FOLDER NAME...      copy camera files into a new run directory (read-only)
  attach --usb-id VID:PID         WSL: keep the camera attached through usbipd-win auto-attach
  bridge serve --root DIR         on the host that owns USB: run doctor/info/gp for clients
  --bridge DIR COMMAND...         from a container: run COMMAND on that host
  scene serve [--port P]          full-screen test scene for a monitor the camera sees
  scene show NAME [--url URL]     show grey|chart|solid:RRGGBB; return once it is drawn

gp options go before the operation: gp [--runs DIR] [--model MODEL] OPERATION ...
Every command prints one JSON object on stdout. Exit status: 0 ok; 1 failed (doctor: not ready;
gp: `sent` says whether the camera received a command); 2 refused, usage error, or nothing was
sent to the camera (no single camera, camera busy or held, no bridge).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# Sibling modules, also under `python3 -I` or PYTHONSAFEPATH, which drop the script's directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bridge  # noqa: E402
import doctor  # noqa: E402
import gphoto  # noqa: E402
import hostlock  # noqa: E402
import ptpusb  # noqa: E402
import scene  # noqa: E402
import usbipd  # noqa: E402


class Parser(argparse.ArgumentParser):
    """Usage errors as JSON too; no abbreviated options, so forwarded arguments mean what they say."""

    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message):
        print(json.dumps({"ok": False, "refused": f"{self.prog}: {message}"}))
        sys.exit(2)


def emit(result: dict, code: int) -> int:
    print(json.dumps(result, indent=2))
    return code


def run_info(usb_id: str | None) -> int:
    cameras = ptpusb.find_cameras(usb_id)
    if len(cameras) != 1:
        return emit({"ok": False, "error": f"expected exactly one PTP camera, found "
                                           f"{[c.model for c in cameras]}; nothing was opened"}, 2)
    camera = cameras[0]
    with hostlock.camera_lock("info"):
        try:
            session = ptpusb.Session(camera, open_session=False).__enter__()
        except ptpusb.PtpError as exc:   # opening or claiming failed: nothing was sent
            return emit({"ok": False, "error": str(exc)}, 2)
        try:
            reply = session.transact(ptpusb.GET_DEVICE_INFO, data_in=True)
        finally:
            session.close()
    hostlock.journal({"op": "info", "ok": reply.ok, "camera": camera.model})
    if not reply.ok:
        return emit({"ok": False, "error": f"GetDeviceInfo answered {reply.name}"}, 1)
    info = ptpusb.parse_device_info(reply.data)
    hexes = {k: [f"0x{v:04X}" for v in info[k]] for k in
             ("operations", "events", "device_properties", "capture_formats", "image_formats")}
    vendor = {"operations": [h for h, v in zip(hexes["operations"], info["operations"]) if v >= 0x9000],
              "device_properties": [h for h, v in zip(hexes["device_properties"], info["device_properties"])
                                    if v >= 0xD000]}
    return emit({"ok": True, "usb": {"model": camera.model, "usb_id": camera.usb_id, "port": camera.port},
                 **info, **hexes, "vendor": vendor}, 0)


def run_gp(args) -> int:
    fields = ("keys", "pairs", "seconds", "target", "label", "expect", "folder", "names")
    kw = {k: getattr(args, k) for k in fields if getattr(args, k, None) is not None}
    result = gphoto.Gphoto(args.runs, model=args.model).run(args.op, **kw)
    return emit(result, 0 if result["ok"] else 1 if result["sent"] else 2)


def scene_name(value: str) -> str:
    if not scene.SCENE.fullmatch(value):
        raise argparse.ArgumentTypeError("a scene is grey, chart or solid:RRGGBB")
    return value


def parser() -> argparse.ArgumentParser:
    top = Parser(prog="camusb.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--bridge", type=Path, metavar="DIR", help="run on the host serving this directory")
    commands = top.add_subparsers(dest="command", required=True)

    d = commands.add_parser("doctor", help="read-only readiness report")
    d.add_argument("--usb-id", metavar="VID:PID")
    i = commands.add_parser("info", help="PTP DeviceInfo over libusb")
    i.add_argument("--usb-id", metavar="VID:PID")

    g = commands.add_parser("gp", help="guarded gphoto2 operations")
    g.add_argument("--runs", type=Path, default=Path("camera-runs"), help="run directories (default ./camera-runs)")
    g.add_argument("--model", help="gphoto2 model name (any case) when several cameras are attached")
    ops = g.add_subparsers(dest="op", required=True)
    for name in ("detect", "summary", "config", "trigger"):
        ops.add_parser(name)
    ops.add_parser("get").add_argument("keys", nargs="+", metavar="KEY")
    ops.add_parser("set").add_argument("pairs", nargs="+", metavar="KEY=VALUE")
    ops.add_parser("preview").add_argument("--seconds", type=int, help="stream length, 1-60 (default 2)")
    c = ops.add_parser("capture")
    c.add_argument("--target", choices=sorted(gphoto.TARGETS))
    c.add_argument("--label", help="added to the run directory name")
    c.add_argument("--expect", action="append", metavar="TAG=VALUE",
                   help="exiftool tag the frame must show, e.g. ISO=400; repeatable")
    ops.add_parser("ls").add_argument("folder", nargs="?")
    dl = ops.add_parser("download")
    dl.add_argument("folder")
    dl.add_argument("names", nargs="+", metavar="NAME")

    commands.add_parser("attach", help="WSL: keep the camera attached with usbipd-win").add_argument(
        "--usb-id", required=True, metavar="VID:PID")

    b = commands.add_parser("bridge", help="serve camusb to containers")
    b.add_argument("action", choices=["serve"])
    b.add_argument("--root", type=Path, required=True, help="directory mounted on both sides")

    s = commands.add_parser("scene", help="monitor test scene")
    s_actions = s.add_subparsers(dest="action", required=True)
    s_actions.add_parser("serve").add_argument("--port", type=int, default=8765)
    show = s_actions.add_parser("show")
    show.add_argument("name", type=scene_name, help="grey, chart or solid:RRGGBB")
    show.add_argument("--url", default="http://localhost:8765")
    return top


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        if args.bridge:
            at = next(i for i, a in enumerate(argv) if a == "--bridge" or a.startswith("--bridge="))
            rest = argv[:at] + argv[at + (1 if "=" in argv[at] else 2):]
            code, out, err = bridge.call(args.bridge, rest)
            sys.stdout.write(out)
            sys.stderr.write(err)
            return code
        if args.command == "doctor":
            report = doctor.doctor(args.usb_id)
            return emit(report, 0 if report["ready"] else 1)
        if args.command == "info":
            return run_info(args.usb_id)
        if args.command == "gp":
            return run_gp(args)
        if args.command == "attach":
            report = usbipd.attach(args.usb_id)
            return emit(report, 0 if report["ok"] else 1)
        if args.command == "bridge":
            bridge.serve(args.root)
            return 0
        if args.command == "scene" and args.action == "serve":
            scene.serve(args.port)
            return 0
        status = scene.show(args.url, args.name, prompt=lambda m: print(m, file=sys.stderr, flush=True))
        return emit({"ok": True, **status}, 0)
    except (gphoto.Refused, hostlock.Busy) as exc:
        return emit({"ok": False, "refused": str(exc)}, 2)
    except bridge.Unreachable as exc:
        return emit({"ok": False, "error": str(exc)}, 2)
    except (ptpusb.PtpError, TimeoutError, ValueError, OSError) as exc:
        return emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 1)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
