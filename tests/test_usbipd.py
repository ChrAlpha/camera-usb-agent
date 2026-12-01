"""usbipd-win attach logic with a fake usbipd.exe; nothing is attached."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

from support import scripts  # noqa: F401
import usbipd

# `usbipd list` as usbipd-win 5 printed it, with the warning it emits on stderr.
LISTING = """Connected:
BUSID  VID:PID    DEVICE                                                        STATE
2-1    04b0:0451  Z 8                                                           {state}
2-10   046d:c53f  LIGHTSPEED Receiver, USB Input Device                         Not shared

Persisted:
GUID                                  DEVICE
"""


class AttachTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="camusb-test-"))
        self.addCleanup(shutil.rmtree, self.temp)
        os.environ["CAMUSB_RUNTIME_DIR"] = str(self.temp / "runtime")
        self.calls = self.temp / "calls.jsonl"
        self.exe = self.temp / "usbipd.exe"
        self.set_state("Shared")
        self.loops, self.present = [], []
        for name, value in (("executable", lambda: str(self.exe)), ("attach_loops", lambda: self.loops),
                            ("wait_present", lambda usb_id, wait_s: self.present)):
            self.addCleanup(setattr, usbipd, name, getattr(usbipd, name))
            setattr(usbipd, name, value)

    def set_state(self, state):
        listing = LISTING.format(state=state)
        self.exe.write_text(f"#!{sys.executable}\nimport json, sys\n"
                            f"open({str(self.calls)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                            f"if sys.argv[1] == 'list': print({listing!r})\n")
        self.exe.chmod(0o755)

    def calls_made(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_parse_list_reads_the_connected_section(self):
        rows = usbipd.parse_list(LISTING.format(state="Attached"))
        self.assertEqual(rows[0], {"busid": "2-1", "usb_id": "04b0:0451", "device": "Z 8", "state": "Attached"})
        self.assertEqual(rows[1]["state"], "Not shared")

    def test_starts_one_auto_attach_loop_and_trusts_wsl_presence(self):
        self.present = [type("Camera", (), {"model": "NIKON DSC Z 8", "node": "/dev/bus/usb/002/013"})()]
        report = usbipd.attach("04B0:0451", wait_s=0)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["started"]["busid"], "2-1")
        for _ in range(100):
            if len(self.calls_made()) == 2:
                break
            time.sleep(0.05)
        self.assertEqual(self.calls_made()[1], ["attach", "--wsl", "--busid", "2-1", "--auto-attach"])

    def test_an_existing_loop_is_reused_and_stale_loops_are_reported(self):
        self.loops = [{"pid": 865, "busid": "2-1"}, {"pid": 901, "busid": "3-1"}]
        report = usbipd.attach("04b0:0451", wait_s=0)
        self.assertNotIn("started", report)
        self.assertEqual(report["stale_loops"], [{"pid": 901, "busid": "3-1"}])
        self.assertEqual(self.calls_made(), [["list"]])

    def test_windows_attached_is_not_trusted_without_wsl_presence(self):
        self.set_state("Attached")
        self.loops = [{"pid": 865, "busid": "2-1"}]
        report = usbipd.attach("04b0:0451", wait_s=0)
        self.assertFalse(report["ok"])
        self.assertIn("whatever Windows reports", report["error"])

    def test_an_unshared_camera_needs_the_person_to_bind_it(self):
        self.set_state("Not shared")
        report = usbipd.attach("04b0:0451", wait_s=0)
        self.assertFalse(report["ok"])
        self.assertIn("usbipd bind --busid 2-1", report["error"])
        self.assertEqual(self.calls_made(), [["list"]])

    def test_a_missing_camera_starts_nothing(self):
        report = usbipd.attach("04b0:0452", wait_s=0)
        self.assertFalse(report["ok"])
        self.assertEqual(self.calls_made(), [["list"]])


if __name__ == "__main__":
    unittest.main()
