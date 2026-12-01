"""Guarded gphoto2 operations.

Every operation finds exactly one matching camera, then runs one gphoto2 invocation
in a fresh run directory and writes result.json beside its artifacts. Nothing is
retried: a timed-out or unverified shutter action may still have fired. Nothing on the
camera is deleted or overwritten. Serial numbers are redacted from stored output, and
result.json names no local paths, so it can be shared.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time

import hostlock

OPS = ("detect", "summary", "config", "get", "set", "preview", "capture", "trigger", "ls", "download")
TARGETS = {"ram": "Internal RAM", "card": "Memory card"}
# Where a capture lands on the camera for each target.
TARGET_PATHS = {"Internal RAM": re.compile(r"/capt\d{4}\.\w+"),
                "Memory card": re.compile(r"/store_[0-9a-fA-F]{8}/.+")}
FOLDER = re.compile(r"/store_[0-9a-fA-F]{8}(/[\w.-]+)*")
# A file name with a stem and an extension; gphoto2 reads bare numbers and ranges as indexes.
FILE_NAME = re.compile(r"[\w-]*[A-Za-z_][\w-]*\.[A-Za-z0-9]{2,4}")
KEY = re.compile(r"[\w/-]+")
LABEL = re.compile(r"[\w.-]{1,48}")
IMAGE = re.compile(r"\.(jpe?g|nef|nrw|cr[23w]|arw|raf|orf|rw2|dng|pef|srw|heic|hif|tiff?)$", re.I)
MAX_DOWNLOADS = 16
MAX_STDOUT = 4 << 20   # a full --list-all-config is far smaller; parse results come from this text


class Refused(ValueError):
    """The request was malformed or unsafe; nothing was sent to the camera."""


def redact(text: str) -> str:
    """Hide serial numbers in --summary lines and in Serial Number configuration blocks."""
    text = re.sub(r"(?im)^([^:\n]*serial[^:\n]*:[ \t]*)\S.*$", r"\1<redacted>", text)
    return re.sub(r"(?m)^(Label: Serial Number\n(?:(?!END$).*\n)*?Current: ).*$", r"\1<redacted>", text)


def invoke(executable: str, args: list[str], cwd: Path, timeout: float, keep_fds: tuple = ()) -> dict:
    started = time.monotonic()
    try:
        done = subprocess.run([executable, *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, env={**os.environ, "LC_ALL": "C"}, check=False, pass_fds=keep_fds)
        record = {"returncode": done.returncode, "timed_out": False}
        out, err = done.stdout, done.stderr
    except subprocess.TimeoutExpired as exc:
        record = {"returncode": None, "timed_out": True}
        out, err = exc.stdout or b"", exc.stderr or b""
    stdout, stderr = redact(out.decode("utf-8", "replace")), redact(err.decode("utf-8", "replace"))
    record.update(args=args, elapsed_s=round(time.monotonic() - started, 3),
                  stdout=stdout[:MAX_STDOUT], stdout_truncated=len(stdout) > MAX_STDOUT, stderr=stderr[-16000:],
                  # gphoto2 goes on with later actions after a failed one and may still exit 0.
                  ok=record["returncode"] == 0 and "*** Error" not in stdout + stderr)
    return record


def parse_detect(stdout: str) -> list[dict]:
    """Rows printed as "%-30s %-16s": a model of 30 or more characters is followed by one space."""
    cameras = []
    for line in stdout.splitlines():
        match = re.fullmatch(r"(.*\S)\s+(usb:\d+,\d+)\s*", line)
        if match:
            cameras.append({"model": match[1].strip(), "port": match[2]})
    return cameras


def parse_config(stdout: str) -> list[dict]:
    """--get-config / --list-all-config blocks in order."""
    entries = []
    for block in re.split(r"^END$", stdout, flags=re.M):
        fields = dict(re.findall(r"^(Label|Readonly|Type|Current): ?(.*)$", block, re.M))
        if "Label" not in fields:
            continue
        path = re.search(r"^(/main/\S+)$", block, re.M)
        entries.append({"path": path[1] if path else None, "label": fields["Label"], "type": fields.get("Type"),
                        "readonly": fields.get("Readonly") == "1", "current": fields.get("Current"),
                        "choices": re.findall(r"^Choice: \d+ (.*)$", block, re.M)})
    return entries


def parse_listing(stdout: str) -> dict:
    """Folders as full paths and files with their folder, from --list-folders / --list-files.

    Each block starts with "There are N folders|files in folder 'PATH'." Newer gphoto2 prints
    image dimensions between a file's size and its MIME type.
    """
    folders, entries, counts, block = [], [], {}, None
    for line in stdout.splitlines():
        head = re.fullmatch(r"There (?:is|are) (no|\d+) (folders?|files?) in folder '(.*)'\.", line)
        if head:
            block = (head[2].startswith("folder"), head[3])
            if not block[0]:
                counts[head[3]] = 0 if head[1] == "no" else int(head[1])
            continue
        if block is None:
            continue
        is_folders, parent = block
        child = re.fullmatch(r" - (.+)", line)
        if is_folders and child:
            folders.append(parent.rstrip("/") + "/" + child[1])
            continue
        row = re.match(r"#(\d+)\s+(\S+)\s+\S*\s+(\d+) KB (?:(\d+x\d+) )?(\S+)", line)
        if not is_folders and row:
            entries.append({"folder": parent, "index": int(row[1]), "name": row[2], "kilobytes": int(row[3]),
                            "mime": row[5], **({"dimensions": row[4]} if row[4] else {})})
    complete = all(n == sum(e["folder"] == f for e in entries) for f, n in counts.items())
    return {"folders": folders, "entries": entries, "complete": complete}


def capture_outcome(stdout: str, target: str) -> dict:
    """The target readback must precede the first new file; every new file must be kept in that target."""
    readback = re.search(r"^Label: Capture Target\n(?:.*\n)*?Current: (.*)$", stdout, re.M)
    first = re.search(r"^New file is in location", stdout, re.M)
    created = re.findall(r"^New file is in location (\S+) on the camera$", stdout, re.M)
    kept = set(re.findall(r"^Keeping file (\S+) on the camera$", stdout, re.M))
    outcome = {"requested": target, "readback": readback[1].strip() if readback else None,
               "camera_files": [{"path": p, "kept": p in kept} for p in created]}
    outcome["verified"] = bool(
        readback and outcome["readback"] == target and first and readback.end() < first.start() and created
        and all(f["kept"] and TARGET_PATHS[target].fullmatch(f["path"]) for f in outcome["camera_files"]))
    return outcome


def split_mjpeg(data: bytes) -> list[bytes]:
    starts = [m.start() for m in re.finditer(rb"\xff\xd8\xff", data)]
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


def expectations(pairs: list[str]) -> list[tuple[str, str]]:
    parsed = []
    for pair in pairs:
        tag, sep, value = pair.partition("=")
        if not sep or not re.fullmatch(r"[\w-]+(:[\w-]+)?", tag):
            raise Refused("--expect takes exiftool TAG=VALUE, e.g. ISO=400 or Nikon:PictureControlName=Standard")
        parsed.append((tag, value))
    return parsed


def check_exif(files: list[Path], wanted: list[tuple[str, str]]) -> dict:
    """Each image file's own metadata must show every expected value, printed or numeric, any case."""
    exiftool = shutil.which("exiftool")
    if not exiftool:
        return {"ok": False, "error": "exiftool is not installed; --expect cannot be checked"}
    report = {"ok": True, "files": {}}
    tags = [f"-{tag}" for tag, _ in wanted]
    for path in files:
        printed, numeric = ({}, {})
        for flags, into in (([], "printed"), (["-n"], "numeric")):
            out = subprocess.run([exiftool, "-j", *flags, *tags, str(path)], capture_output=True, text=True)
            values = json.loads(out.stdout or "[{}]")[0]
            (printed if into == "printed" else numeric).update(values)
        seen = {}
        for tag, value in wanted:
            name = tag.split(":")[-1]
            got = [str(v) for v in (printed.get(name), numeric.get(name)) if v is not None]
            match = any(g.strip().lower() == value.strip().lower() for g in got)
            seen[tag] = {"expected": value, "found": got[0] if got else None, "match": match}
            report["ok"] &= match
        report["files"][path.name] = seen
    return report


def plan(op: str, **kw) -> tuple[list[str], float]:
    """gphoto2 arguments and timeout for one operation; raises Refused for anything unsafe."""
    if op == "detect":
        return [], 0
    if op == "summary":
        return ["--summary"], 30
    if op == "config":
        return ["--list-all-config"], 60
    if op == "get":
        keys = kw.get("keys") or []
        if not keys or not all(isinstance(k, str) and KEY.fullmatch(k) for k in keys):
            raise Refused("get needs one or more configuration keys")
        return [a for k in keys for a in ("--get-config", k)], 30
    if op == "set":
        pairs = kw.get("pairs") or []
        if not pairs or not all(isinstance(p, str) and "=" in p and KEY.fullmatch(p.split("=", 1)[0])
                                for p in pairs):
            raise Refused("set needs KEY=VALUE pairs")
        keys = [p.split("=", 1)[0] for p in pairs]
        if len(set(keys)) != len(keys):
            raise Refused("set each key once")
        # Read every key back in the same invocation, after all writes.
        return [a for p in pairs for a in ("--set-config-value", p)] + \
               [a for k in keys for a in ("--get-config", k)], 60
    if op == "preview":
        seconds = kw.get("seconds", 2)
        if type(seconds) is not int or not 1 <= seconds <= 60:
            raise Refused("preview seconds must be an integer from 1 to 60")
        # A stream, not --capture-preview: single previews can return a long-stale buffered frame.
        return ["--capture-movie", f"{seconds}s"], seconds + 30
    if op == "capture":
        target = TARGETS.get(kw.get("target", "ram"))
        if not target:
            raise Refused("capture target is ram or card")
        if kw.get("label") is not None and not (isinstance(kw["label"], str) and LABEL.fullmatch(kw["label"])):
            raise Refused("label may use letters, digits, '.', '_' and '-' (at most 48)")
        if expectations(kw.get("expect") or []) and not shutil.which("exiftool"):
            raise Refused("--expect needs exiftool (Debian/Ubuntu: libimage-exiftool-perl); nothing was sent")
        # The target may persist between invocations, so pin and read it back every time. A pin that
        # does not take still shoots, into the old target; --keep on every capture means that shot
        # can never be downloaded and then deleted from the card.
        # RAW+JPEG may arrive as two files; the short wait collects a late second one.
        return ["--set-config-value", f"capturetarget={target}", "--get-config", "capturetarget",
                "--keep", "--filename", "shot-%03n.%C", "--capture-image-and-download",
                "--wait-event-and-download", "3s"], 120
    if op == "trigger":
        # Shutter only, to the card, nothing downloaded: a body that may hang during the shot
        # then cannot turn a failed download into a failed shot. Verify the file with ls.
        return ["--set-config-value", "capturetarget=Memory card", "--get-config", "capturetarget",
                "--trigger-capture"], 60
    if op == "ls":
        folder = kw.get("folder")
        if folder is None:
            return ["--list-folders", "--recurse"], 60
        if not isinstance(folder, str) or not FOLDER.fullmatch(folder) or ".." in folder:
            raise Refused("folder must be a camera storage path such as /store_00010001/DCIM/100NIKON")
        return ["--folder", folder, "--no-recurse", "--list-files"], 60
    if op == "download":
        folder, names = kw.get("folder"), kw.get("names")
        if not isinstance(folder, str) or not FOLDER.fullmatch(folder) or ".." in folder:
            raise Refused("folder must be a camera storage path such as /store_00010001/DCIM/100NIKON")
        if (not isinstance(names, list) or not 1 <= len(names) <= MAX_DOWNLOADS or len(set(names)) != len(names)
                or not all(isinstance(n, str) and FILE_NAME.fullmatch(n) for n in names)):
            raise Refused(f"download needs 1 to {MAX_DOWNLOADS} distinct file names such as DSC_0001.NEF")
        return ["--folder", folder, *[a for n in names for a in ("--get-file", n)]], 60 + 60 * len(names)
    raise Refused(f"unknown operation {op!r}")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


SHUTTER_OPS = ("capture", "trigger")


class Gphoto:
    def __init__(self, runs: Path, executable: str = "gphoto2", model: str | None = None):
        self.runs = Path(runs).resolve()
        self.executable = shutil.which(executable) or ""
        if not self.executable:
            raise Refused("gphoto2 is not installed on this machine")
        self.model = model

    def run(self, op: str, **kw) -> dict:
        args, timeout = plan(op, **kw)
        with hostlock.camera_lock(f"gp {op}") as lock_fd:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            label = f"-{kw['label']}" if kw.get("label") else ""
            directory = self.runs / f"{stamp}-{op}{label}-{secrets.token_hex(3)}"
            directory.mkdir(parents=True)
            # Who called is journaled privately; result.json is evidence meant to be shared.
            result = {"id": directory.name, "op": op, "request": kw, "started_unix": round(time.time(), 3),
                      "status": "running", "ok": False, "sent": False}
            # If this process is killed, these two records say an operation started and never finished.
            (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
            hostlock.journal({"op": f"gp {op}", "phase": "start", "run_dir": str(directory)})
            self._execute(op, kw, args, timeout, directory, result, lock_fd)
        result["files"] = [{"path": p.name, "bytes": p.stat().st_size, "sha256": sha256(p)}
                           for p in sorted(directory.iterdir())
                           if p.is_file() and not p.is_symlink() and p.name != "result.json"]
        self._check_files(op, kw, directory, result)
        if op in SHUTTER_OPS and result["sent"] and not result["ok"]:
            result["error"] += "; the shutter may have fired; not retried"
        result.update(status="finished", elapsed_s=round(time.time() - result["started_unix"], 3))
        (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        result["run_dir"] = str(directory)   # for the caller only; the stored file stays path-free
        hostlock.journal({"op": f"gp {op}", "phase": "end", "ok": result["ok"], "sent": result["sent"],
                          "camera": result.get("camera"), "run_dir": str(directory)})
        return result

    def _execute(self, op, kw, args, timeout, directory, result, lock_fd) -> None:
        detection = invoke(self.executable, ["--auto-detect"], directory, 30)
        cameras = parse_detect(detection["stdout"])
        wanted = (self.model or "").casefold()
        matching = [c for c in cameras if not wanted or c["model"].casefold() == wanted]
        result.update(detection=detection, cameras=cameras)
        if op == "detect":
            result["ok"] = detection["ok"]
            return
        if not detection["ok"] or len(matching) != 1:
            result["error"] = (f"expected exactly one camera{' ' + repr(self.model) if self.model else ''}, "
                               f"found {[c['model'] for c in matching]}; nothing was sent")
            return
        # The port changes whenever the camera re-enumerates, so it is detected on every operation.
        camera = result["camera"] = matching[0]
        result["sent"] = True
        # gphoto2 inherits the lock: if this process is killed, the lock lasts until gphoto2 exits.
        command = result["command"] = invoke(
            self.executable, ["--camera", camera["model"], "--port", camera["port"], *args], directory, timeout,
            keep_fds=(lock_fd,))
        result["ok"] = command["ok"]
        if command["timed_out"]:
            result["error"] = "timed out; the camera's state is unknown"
        elif not command["ok"]:
            result["error"] = "gphoto2 reported an error; see command.stderr"
        stdout = command["stdout"]
        if op in ("get", "set", "config"):
            result["config"] = parse_config(stdout)
        if op == "set" and command["ok"]:
            wanted_values = [p.split("=", 1)[1] for p in kw["pairs"]]
            got = [e["current"] for e in result["config"]]
            if got != wanted_values:
                result.update(ok=False, error=f"read back {got} after setting {wanted_values}")
        if op == "capture":
            result["capture_target"] = capture_outcome(stdout, TARGETS[kw.get("target", "ram")])
            if result["ok"] and not result["capture_target"]["verified"]:
                result.update(ok=False, error="the capture target or the new files were not verified")
        if op == "trigger":
            readback = re.search(r"^Label: Capture Target\n(?:.*\n)*?Current: (.*)$", stdout, re.M)
            result["capture_target"] = {"requested": "Memory card", "readback": readback[1].strip() if readback else None}
            if result["ok"] and result["capture_target"]["readback"] != "Memory card":
                result.update(ok=False, error="the capture target was not verified")
        if op == "ls":
            result["listing"] = parse_listing(stdout)
            if result["ok"] and not result["listing"]["complete"]:
                result.update(ok=False, error="the camera listing was incomplete")

    @staticmethod
    def _check_files(op, kw, directory, result) -> None:
        images = [directory / f["path"] for f in result["files"] if IMAGE.search(f["path"])]
        if op == "preview" and result["ok"]:
            # gphoto2 names the stream itself (movie.mjpg) whatever --filename says.
            streams = [directory / f["path"] for f in result["files"] if f["path"].endswith(".mjpg")]
            frames = split_mjpeg(streams[0].read_bytes()) if streams else []
            unique = len({hashlib.sha256(f).digest() for f in frames})
            result["stream"] = {"frames_returned": len(frames), "unique_frames": unique}
            if frames:
                (directory / "last-frame.jpg").write_bytes(frames[-1])
                result["files"].append({"path": "last-frame.jpg", "bytes": len(frames[-1]),
                                        "sha256": hashlib.sha256(frames[-1]).hexdigest()})
            if unique < 2:
                result.update(ok=False, error=f"the stream held {unique} distinct frame(s); the camera returned a "
                                              "stale or no live view")
        if op == "capture" and result["ok"]:
            if not images:
                result.update(ok=False, error="the capture finished without an image file")
            elif kw.get("expect"):
                # RAW and JPEG of one shot carry the same settings; read the JPEG when there is one.
                jpegs = [p for p in images if re.search(r"\.jpe?g$", p.name, re.I)]
                result["exif"] = check_exif(jpegs or images, expectations(kw["expect"]))
                if not result["exif"]["ok"]:
                    result.update(ok=False, error="the frame's own metadata does not show the expected camera "
                                                  "state; compare result.exif")
        if op == "download" and result["ok"] and sorted(f["path"] for f in result["files"]) != sorted(kw["names"]):
            result.update(ok=False, error="downloaded files differ from the requested names")
