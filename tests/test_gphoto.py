"""gphoto2 operations against fake_gphoto2.py; no camera involved."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from support import scripts
import gphoto
import hostlock

FAKE = Path(__file__).with_name("fake_gphoto2.py")
# A complete 1x1 JPEG; exiftool can write EXIF tags into it.
TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb004300030202020203020202030303030406040404040408060605060908"
    "0a0a090809090a0c0f0c0a0b0e0b09090d110d0e0f101011100a0c12131210130f101010ffc9000b080001000101011100ffcc00"
    "0600101005ffda0008010100003f00d2cf20ffd9")


def radio(label, current, choices):
    return {"label": label, "current": current, "choices": choices}


def camera_state():
    return {
        "cameras": [{"model": "Nikon Z8", "port": "usb:002,011"}],
        "config": {
            "capturetarget": radio("Capture Target", "Internal RAM", ["Internal RAM", "Memory card"]),
            "iso": radio("ISO Speed", "64", ["64", "100", "400", "1600"]),
            "expprogram": radio("Exposure Program", "A", ["M", "P", "A", "S"]),
            "shutterspeed": {"label": "Shutter Speed", "current": "0.0020s", "choices": ["0.0020s"], "readonly": 1},
        },
        "card": ["ABC_6291.JPG", "ABC_6291.NEF"],
    }


class GphotoTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="camusb-test-"))
        self.addCleanup(shutil.rmtree, self.temp)
        os.environ["CAMUSB_RUNTIME_DIR"] = str(self.temp / "runtime")
        self.state = self.temp / "state.json"
        self.write(camera_state())
        os.environ["FAKE_GPHOTO2_STATE"] = str(self.state)
        launcher = self.temp / "gphoto2"
        launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        launcher.chmod(0o755)
        self.camera = gphoto.Gphoto(self.temp / "runs", executable=str(launcher))

    def write(self, state):
        self.state.write_text(json.dumps(state))

    def update(self, **changes):
        state = json.loads(self.state.read_text())
        state.update(changes)
        self.write(state)

    def calls(self):
        return json.loads(self.state.read_text()).get("calls", [])

    def shutter_calls(self):
        return [c for c in self.calls() if "--capture-image-and-download" in c]

    def test_every_operation_detects_the_port_and_records_evidence(self):
        result = self.camera.run("get", keys=["iso"])
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(self.calls()[1][:4], ["--camera", "Nikon Z8", "--port", "usb:002,011"])
        run = Path(result["run_dir"])
        stored = json.loads((run / "result.json").read_text())
        self.assertEqual((stored["status"], stored["config"][0]["current"]), ("finished", "64"))
        # Who called and where stays in the private journal; result.json is shareable evidence.
        self.assertFalse({"caller", "run_dir"} & set(stored))
        self.assertNotIn(str(self.temp), json.dumps(stored))
        start, end = hostlock.recent()[-2:]
        self.assertEqual([(e["op"], e["phase"], e["run_dir"]) for e in (start, end)],
                         [("gp get", "start", str(run)), ("gp get", "end", str(run))])
        self.assertEqual(end["pid"], os.getpid())

    def test_long_model_names_are_detected(self):
        # gphoto2 prints "%-30s %-16s": a 30+ character model is followed by a single space.
        state = camera_state()
        state["cameras"] = [{"model": "Canon PowerShot SX730 HS (PTP mode)", "port": "usb:001,007"}]
        self.write(state)
        result = self.camera.run("summary")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["camera"]["model"], "Canon PowerShot SX730 HS (PTP mode)")

    def test_absent_or_ambiguous_camera_gets_no_command(self):
        for cameras in ([], [{"model": "Nikon Z8", "port": "usb:002,011"}, {"model": "Nikon Z8", "port": "usb:002,012"}]):
            with self.subTest(cameras=cameras):
                state = camera_state()
                state["cameras"] = cameras
                self.write(state)
                result = self.camera.run("capture")
                self.assertFalse(result["ok"])
                self.assertIn("nothing was sent", result["error"])
                self.assertEqual(self.calls(), [["--auto-detect"]])

    def test_model_selects_one_of_several_cameras(self):
        state = camera_state()
        state["cameras"].append({"model": "Canon EOS R5", "port": "usb:001,004"})
        self.write(state)
        camera = gphoto.Gphoto(self.camera.runs, executable=self.camera.executable, model="Canon EOS R5")
        self.assertTrue(camera.run("summary")["ok"])
        self.assertEqual(self.calls()[1][:4], ["--camera", "Canon EOS R5", "--port", "usb:001,004"])

    def test_serial_numbers_never_reach_stored_output(self):
        for op in ("summary", "config"):
            result = self.camera.run(op)
            self.assertTrue(result["ok"], result.get("error"))
            stored = Path(result["run_dir"], "result.json").read_text()
            self.assertNotIn("FAKE-SERIAL-0001", stored)
            self.assertIn("<redacted>", stored)

    def test_set_reads_back_and_fails_when_the_camera_keeps_another_value(self):
        result = self.camera.run("set", pairs=["iso=400"])
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(self.calls()[1][4:], ["--set-config-value", "iso=400", "--get-config", "iso"])
        self.update(ignore_writes={"iso": "1600"})
        result = self.camera.run("set", pairs=["iso=100"])
        self.assertFalse(result["ok"])
        self.assertIn("read back ['1600']", result["error"])

    def test_error_text_fails_the_operation_even_with_exit_status_zero(self):
        result = self.camera.run("set", pairs=["shutterspeed=0.5000s"])
        self.assertEqual(result["command"]["returncode"], 0)
        self.assertFalse(result["ok"])

    def test_capture_pins_the_target_reads_it_back_first_and_keeps_both_files(self):
        for target, prefix in (("card", "/store_00010001/DCIM/"), ("ram", "/capt")):
            with self.subTest(target=target):
                result = self.camera.run("capture", target=target)
                self.assertTrue(result["ok"], result.get("error"))
                outcome = result["capture_target"]
                self.assertTrue(outcome["verified"])
                self.assertTrue(all(f["path"].startswith(prefix) and f["kept"] for f in outcome["camera_files"]))
                self.assertEqual(sorted(Path(f["path"]).suffix.lower() for f in result["files"]), [".jpg", ".nef"])

    def test_a_ram_capture_whose_pin_does_not_take_deletes_nothing_from_the_card(self):
        state = camera_state()
        state["config"]["capturetarget"]["current"] = "Memory card"   # left there by an earlier card capture
        state["ignore_writes"] = {"capturetarget": "Memory card"}
        self.write(state)
        result = self.camera.run("capture", target="ram")
        self.assertFalse(result["ok"])
        self.assertIn("the shutter may have fired", result["error"])
        self.assertNotIn("Deleting file", result["command"]["stdout"])
        self.assertTrue(all("--keep" in call for call in self.shutter_calls()))

    def test_expect_without_exiftool_is_refused_before_the_shutter(self):
        real = gphoto.shutil.which
        self.addCleanup(setattr, gphoto.shutil, "which", real)
        gphoto.shutil.which = lambda name: None if name == "exiftool" else real(name)
        with self.assertRaisesRegex(gphoto.Refused, "exiftool"):
            self.camera.run("capture", expect=["ISO=400"])
        self.assertEqual(self.calls(), [])

    def test_an_interrupted_capture_keeps_the_lock_until_gphoto2_exits_and_leaves_evidence(self):
        self.update(stall_s=2)
        env = dict(os.environ, PATH=f"{self.temp}:{os.environ['PATH']}")
        process = subprocess.Popen([sys.executable, str(scripts / "camusb.py"), "gp", "--runs", str(self.camera.runs),
                                    "capture"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while not self.state.with_suffix(".stalling").exists():
            self.assertLess(time.monotonic(), deadline, "gphoto2 never started")
            time.sleep(0.05)
        process.kill()   # what a harness timeout or kill -9 does
        process.wait()
        self.assertIsNotNone(hostlock.holder(), "the lock must outlive the killed caller while gphoto2 runs")
        run = next(self.camera.runs.iterdir())
        self.assertEqual(json.loads((run / "result.json").read_text())["status"], "running")
        self.assertEqual([e["phase"] for e in hostlock.recent()], ["start"])
        deadline = time.monotonic() + 10
        while hostlock.holder() is not None:
            self.assertLess(time.monotonic(), deadline, "the lock was never released")
            time.sleep(0.05)


    def test_unverified_or_failed_capture_is_reported_and_never_repeated(self):
        for flaw in ({"drop_keep": True}, {"shutter_fails": True}):
            with self.subTest(flaw=flaw):
                state = camera_state()
                state.update(flaw)
                self.write(state)
                result = self.camera.run("capture", target="card")
                self.assertFalse(result["ok"])
                self.assertEqual(len(self.shutter_calls()), 1)

    def test_capture_timeout_is_unknown_and_not_retried(self):
        self.update(stall_s=3)
        directory = self.temp / "stall"
        directory.mkdir()
        record = gphoto.invoke(self.camera.executable, ["--camera", "Nikon Z8", "--capture-image-and-download"],
                               directory, timeout=0.5)
        self.assertEqual((record["timed_out"], record["returncode"], record["ok"]), (True, None, False))

    def test_capture_checks_the_frames_own_metadata(self):
        exiftool = shutil.which("exiftool")
        if not exiftool:
            self.skipTest("exiftool is not installed")
        template = self.temp / "template.jpg"
        template.write_bytes(TINY_JPEG)
        subprocess.run([exiftool, "-q", "-overwrite_original", "-ISO=12800", "-ColorSpace=sRGB", str(template)],
                       check=True)
        self.update(jpeg_template=str(template))
        good = self.camera.run("capture", expect=["ISO=12800", "ColorSpace=srgb", "ExifIFD:ColorSpace=1"],
                               label="L1-iso12800")
        self.assertTrue(good["ok"], good.get("error"))
        self.assertIn("-capture-L1-iso12800-", good["id"])
        bad = self.camera.run("capture", expect=["ISO=400"])
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["exif"]["files"]["shot-001.jpg"]["ISO"]["found"], "12800")

    def test_preview_keeps_the_last_frame_and_flags_a_stale_stream(self):
        result = self.camera.run("preview")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["stream"], {"frames_returned": 30, "unique_frames": 30})
        self.assertEqual(Path(result["run_dir"], "last-frame.jpg").read_bytes(),
                         b"\xff\xd8\xff\xe0frame-29\xff\xd9")
        self.update(frames=["\xff\xd8\xff\xe0same\xff\xd9"] * 25)
        stale = self.camera.run("preview")
        self.assertFalse(stale["ok"])
        self.assertIn("stale", stale["error"])
        self.assertNotIn("--capture-preview", sum(self.calls(), []))

    def test_listing_gives_full_paths_dimensions_and_rejects_an_incomplete_list(self):
        folder = "/store_00010001/DCIM/101NCZ_8"
        listed = self.camera.run("ls", folder=folder)
        self.assertTrue(listed["ok"], listed.get("error"))
        self.assertIn("--no-recurse", self.calls()[-1])
        self.assertEqual([(e["folder"], e["name"], e["mime"], e.get("dimensions")) for e in listed["listing"]["entries"]],
                         [(folder, "ABC_6291.JPG", "image/jpeg", "8256x5504"),
                          (folder, "ABC_6291.NEF", "application/x-unknown", None)])
        self.update(listed=1)
        self.assertFalse(self.camera.run("ls", folder=folder)["ok"])
        folders = self.camera.run("ls")["listing"]["folders"]
        self.assertIn("/store_00020001/DCIM/101NCZ_8", folders)
        self.assertEqual(len(folders), len(set(folders)))
        self.assertTrue(self.camera.run("ls", folder="/store_00010001/DCIM")["ok"])

    def test_recursive_file_listing_is_attributed_per_folder(self):
        stdout = ("There is no file in folder '/store_00010001/DCIM'.\n"
                  "There are 1 files in folder '/store_00010001/DCIM/101NCZ_8'.\n"
                  "#1     ABC_0001.NEF  rd 54384 KB application/x-unknown 1793501005\n")
        listing = gphoto.parse_listing(stdout)
        self.assertTrue(listing["complete"])
        self.assertEqual(listing["entries"][0]["folder"], "/store_00010001/DCIM/101NCZ_8")

    def test_download_into_a_fresh_directory_by_exact_name(self):
        folder = "/store_00010001/DCIM/101NCZ_8"
        got = self.camera.run("download", folder=folder, names=["ABC_6291.NEF", "ABC_6291.JPG"])
        self.assertTrue(got["ok"], got.get("error"))
        missing = self.camera.run("download", folder=folder, names=["ABC_6292.NEF", "ABC_6291.JPG"])
        self.assertFalse(missing["ok"])
        self.assertNotEqual(got["run_dir"], missing["run_dir"])

    def test_unsafe_requests_never_reach_gphoto2(self):
        folder = "/store_00010001/DCIM/101NCZ_8"
        for op, kw in (("erase", {}), ("get", {}), ("get", {"keys": ["iso;rm"]}), ("set", {"pairs": ["iso"]}),
                       ("set", {"pairs": ["iso=1", "iso=2"]}), ("preview", {"seconds": 600}),
                       ("capture", {"target": "flash"}), ("capture", {"label": "../x"}),
                       ("capture", {"expect": ["ISO"]}), ("ls", {"folder": "/"}),
                       ("ls", {"folder": folder + "/../.."}), ("download", {"folder": folder, "names": []}),
                       ("download", {"folder": folder, "names": ["0002"]}),
                       ("download", {"folder": folder, "names": ["1-3"]}),
                       ("download", {"folder": folder, "names": ["../ABC_6291.NEF"]}),
                       ("download", {"folder": folder, "names": ["ABC_6291.NEF", "ABC_6291.NEF"]})):
            with self.subTest(op=op, kw=kw), self.assertRaises(gphoto.Refused):
                self.camera.run(op, **kw)
        self.assertEqual(self.calls(), [])

    def test_nothing_on_the_camera_is_deleted_or_overwritten(self):
        self.camera.run("capture", target="card")
        self.camera.run("download", folder="/store_00010001/DCIM/101NCZ_8", names=["ABC_6291.JPG"])
        forbidden = {"--delete-file", "--delete-all-files", "--force-overwrite", "--upload-file", "--rmdir"}
        self.assertFalse(forbidden & set(sum(self.calls(), [])))


if __name__ == "__main__":
    unittest.main()
