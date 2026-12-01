"""A stand-in for the gphoto2 CLI that prints what gphoto2 printed for a real Nikon Z 8.

State lives in the JSON file named by FAKE_GPHOTO2_STATE, so tests can shape the camera
and read back every invocation. Like gphoto2, it goes on after a failed action and may
exit 0, deletes downloaded files from the camera unless --keep is given, and names preview
streams itself. It keeps the capture target between invocations, which libgphoto2 may do.
"""

import json
import os
from pathlib import Path
import shutil
import sys

state_path = Path(os.environ["FAKE_GPHOTO2_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
state.setdefault("calls", []).append(args)
errors = 0


def save_and_exit(code=0):
    state_path.write_text(json.dumps(state))
    sys.exit(code)


def option_values(name):
    return [args[i + 1] for i, a in enumerate(args) if a == name]


def block(key):
    config = state["config"][key]
    lines = [f"/main/settings/{key}", f"Label: {config['label']}", f"Readonly: {int(config.get('readonly', 0))}",
             f"Type: {config.get('type', 'RADIO')}", f"Current: {config['current']}"]
    lines += [f"Choice: {i} {c}" for i, c in enumerate(config.get("choices", []))]
    return "\n".join(lines + ["END"])


if "--auto-detect" in args:
    print("Model                          Port")
    print("----------------------------------------------------------")
    for camera in state["cameras"]:
        print("%-30s %-16s" % (camera["model"], camera["port"]))   # gphoto2's own row format
    save_and_exit()

if state.get("stall_s") and "--camera" in args:   # camera operations only, not --version
    import time
    state_path.with_suffix(".stalling").write_text(str(os.getpid()))
    time.sleep(state["stall_s"])

if "--summary" in args:
    print("Camera summary:\nManufacturer: Nikon Corporation\nModel: Z 8\n  Version: V1.00\n"
          "  Serial Number: FAKE-SERIAL-0001\nVendor Extension ID: 0xa (1.10)")
    save_and_exit()

for pair in option_values("--set-config-value"):
    key, value = pair.split("=", 1)
    config = state["config"].get(key)
    if config is None:
        print(f"*** Error ***\n{key} not found in configuration tree.", file=sys.stderr)
        errors += 1
    elif value not in config.get("choices", [value]) or config.get("readonly"):
        print(f"*** Error ***\nFailed to set new value {value} for {key}.", file=sys.stderr)
        errors += 1
    else:
        config["current"] = state.get("ignore_writes", {}).get(key, value)

if "--list-all-config" in args:
    print("\n".join(block(k) for k in state["config"]))
    print("/main/status/serialnumber\nLabel: Serial Number\nReadonly: 0\nType: TEXT\nCurrent: FAKE-SERIAL-0001\nEND")

for key in option_values("--get-config"):
    if key in state["config"]:
        print(block(key))
    else:
        print(f"*** Error ***\n{key} not found in configuration tree.", file=sys.stderr)
        errors += 1

if "--capture-movie" in args:
    frames = state.get("frames", [b"\xff\xd8\xff\xe0frame-%d\xff\xd9" % i for i in range(30)])
    frames = [f.encode("latin-1") if isinstance(f, str) else f for f in frames]
    print("Capturing preview frames as movie to 'movie.mjpg' for 2 seconds.")
    Path("movie.mjpg").write_bytes(b"".join(frames))
    print(f"Movie capture finished ({len(frames)} frames)")

if "--capture-image-and-download" in args:
    target = state["config"]["capturetarget"]["current"]
    if state.get("shutter_fails"):
        print("*** Error ***\nAn error occurred in the io-library ('Unspecified error')", file=sys.stderr)
        save_and_exit(1)
    number = state.setdefault("shots", 0) + 1
    state["shots"] = number
    if target == "Memory card":
        paths = [f"/store_00010001/DCIM/101NCZ_8/ABC_{number:04d}.JPG",
                 f"/store_00010001/DCIM/101NCZ_8/ABC_{number:04d}.NEF"]
    else:
        paths = ["/capt0000.jpg", "/capt0001.nef"]
    for index, path in enumerate(paths, 1):
        print(f"New file is in location {path} on the camera")
        local = f"shot-{index:03d}.{path.rsplit('.', 1)[1]}"
        template = state.get("jpeg_template") if path.lower().endswith(".jpg") else None
        if template:
            shutil.copy(template, local)
        else:
            Path(local).write_bytes(b"fake " + path.encode())
        print(f"Saving file as {local}")
        if "--keep" not in args:
            print(f"Deleting file {path} on the camera")
        elif not state.get("drop_keep"):
            print(f"Keeping file {path} on the camera")

if "--list-folders" in args:
    # Recursive listing as gphoto2 prints it: one block per folder.
    print("There are 2 folders in folder '/'.\n - store_00010001\n - store_00020001")
    for slot in ("store_00010001", "store_00020001"):
        print(f"There is 1 folder in folder '/{slot}'.\n - DCIM")
        print(f"There are 2 folders in folder '/{slot}/DCIM'.\n - 100NCZ_8\n - 101NCZ_8")
        for leaf in ("100NCZ_8", "101NCZ_8"):
            print(f"There are 0 folders in folder '/{slot}/DCIM/{leaf}'.")


def print_files(folder, names):
    shown = names[:state.get("listed", len(names))]
    print(f"There are {len(names)} files in folder '{folder}'." if names else f"There is no file in folder '{folder}'.")
    for i, name in enumerate(shown, 1):
        dims = "8256x5504 image/jpeg" if name.endswith(".JPG") else "application/x-unknown"
        print(f"#{i}     {name}               rd 25068 KB {dims} 1793501005")


if "--list-files" in args:
    folder = option_values("--folder")[0]
    if folder.count("/") <= 2:   # a store or DCIM folder: its own files, then (when recursing) the leaves
        print_files(folder, [])
        if "--no-recurse" not in args:
            print_files(folder.rstrip("/") + "/101NCZ_8", state.get("card", []))
    else:
        print_files(folder, state.get("card", []))

for name in option_values("--get-file"):
    if name in state.get("card", []):
        Path(name).write_bytes(b"card " + name.encode())
    else:
        print(f"*** Error ***\nFile '{name}' does not exist.\n*** Error (-108: 'File not found') ***",
              file=sys.stderr)
        errors += 1

# Real gphoto2 returns 0 after an earlier action failed when a later one succeeded.
save_and_exit(1 if errors and state.get("exit_nonzero_on_error") else 0)
