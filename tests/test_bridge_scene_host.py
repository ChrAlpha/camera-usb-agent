"""Bridge socket round trip, monitor scene handshake, host lock, journal and doctor; no camera."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import urlopen

from support import scripts
import bridge
import doctor
import hostlock
import ptpusb
import scene

FAKE = Path(__file__).with_name("fake_gphoto2.py")
CAMUSB = scripts / "camusb.py"


class Temp(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="camusb-test-"))
        self.addCleanup(shutil.rmtree, self.temp)
        self.env = dict(os.environ, CAMUSB_RUNTIME_DIR=str(self.temp / "runtime"))
        os.environ["CAMUSB_RUNTIME_DIR"] = self.env["CAMUSB_RUNTIME_DIR"]


class BridgeTests(Temp):
    def setUp(self):
        super().setUp()
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gphoto2").write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        (bin_dir / "gphoto2").chmod(0o755)
        state = self.temp / "state.json"
        state.write_text(json.dumps({
            "cameras": [{"model": "Nikon Z8", "port": "usb:002,011"}],
            "config": {"capturetarget": {"label": "Capture Target", "current": "Internal RAM",
                                         "choices": ["Internal RAM", "Memory card"]}}}))
        self.env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_GPHOTO2_STATE=str(state))
        self.root = self.temp / "shared"
        self.server = subprocess.Popen([sys.executable, str(CAMUSB), "bridge", "serve", "--root", str(self.root)],
                                       env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop)
        for _ in range(200):
            if (self.root / "bridge.sock").exists():
                break
            if self.server.poll() is not None:
                self.fail(self.server.communicate()[1])
            time.sleep(0.02)
        # The container sees the shared directory under another path.
        self.mounted = self.temp / "container-view"
        self.mounted.symlink_to(self.root)

    def stop(self):
        self.server.terminate()
        self.server.communicate(timeout=5)

    def client(self, *argv):
        done = subprocess.run([sys.executable, str(CAMUSB), "--bridge", str(self.mounted), *argv],
                              env=self.env, capture_output=True, text=True, timeout=60)
        return done.returncode, json.loads(done.stdout) if done.stdout.strip() else {}, done.stderr

    def test_capture_runs_on_the_host_with_paths_seen_from_the_client(self):
        code, result, _ = self.client("gp", "capture", "--label", "via-bridge")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["run_dir"].startswith(str(self.mounted / "runs")))
        self.assertTrue(Path(result["run_dir"], "result.json").exists())
        self.assertEqual((result["bridge"]["same_code"], result["bridge"]["server_restart_needed"]), (True, False))
        end = hostlock.recent()[-1]
        self.assertEqual((end["phase"], end["bridge_client"]["cwd"]), ("end", os.getcwd()))

    def test_only_camera_commands_are_forwarded_and_the_host_picks_the_run_directory(self):
        code, result, _ = self.client("scene", "serve")
        self.assertEqual(code, 2)
        self.assertIn("forwards only", result["refused"])
        for runs in (["--runs", "/tmp/elsewhere"], ["--runs=/tmp/elsewhere"]):
            code, result, _ = self.client("gp", *runs, "summary")
            self.assertEqual(code, 2)
            self.assertIn("chooses the run directory", result["refused"])

    def test_abbreviated_options_are_refused_as_json(self):
        for argv in (["--br", str(self.mounted), "doctor"], ["--bridge", str(self.mounted), "gp", "--ru", "/x", "summary"]):
            done = subprocess.run([sys.executable, str(CAMUSB), *argv], env=self.env, capture_output=True, text=True,
                                  timeout=60)
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            self.assertIn("refused", json.loads(done.stdout))

    def test_doctor_answers_while_a_forwarded_operation_runs(self):
        state = json.loads(Path(self.env["FAKE_GPHOTO2_STATE"]).read_text())
        Path(self.env["FAKE_GPHOTO2_STATE"]).write_text(json.dumps({**state, "stall_s": 4}))
        slow = subprocess.Popen([sys.executable, str(CAMUSB), "--bridge", str(self.mounted), "gp", "summary"],
                                env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(slow.wait)
        marker = Path(self.env["FAKE_GPHOTO2_STATE"]).with_suffix(".stalling")
        deadline = time.monotonic() + 10
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        started = time.monotonic()
        _, report, _ = self.client("doctor")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(report["activity"]["in_progress"]["operation"], "gp summary")

    def test_a_forwarded_command_that_died_is_an_error_not_a_refusal(self):
        import socketserver
        root = self.temp / "dying"
        root.mkdir()

        class Reply(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(json.dumps({"returncode": -9, "stdout": "", "stderr": ""}).encode() + b"\n")

        server = socketserver.UnixStreamServer(str(root / "bridge.sock"), Reply)
        threading.Thread(target=server.handle_request, daemon=True).start()
        self.addCleanup(server.server_close)
        code, out, _ = bridge.call(root, ["gp", "capture"])
        self.assertEqual(code, 1)
        self.assertIn("may have reached the camera", json.loads(out)["error"])

    def test_an_absent_bridge_is_reported_and_nothing_is_sent(self):
        done = subprocess.run([sys.executable, str(CAMUSB), "--bridge", str(self.temp / "nobody"), "gp", "summary"],
                              env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 2)
        self.assertIn("no bridge answers", json.loads(done.stdout)["error"])

    def test_a_second_server_on_the_same_directory_is_refused(self):
        done = subprocess.run([sys.executable, str(CAMUSB), "bridge", "serve", "--root", str(self.root)],
                              env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn("another bridge already serves", done.stdout)

    def test_socket_is_removed_when_the_server_stops(self):
        self.stop()
        self.assertFalse((self.root / "bridge.sock").exists())
        self.server = subprocess.Popen(["true"])


class PageSimulator(threading.Thread):
    """What the browser page does: poll /state, draw, acknowledge with the token."""

    def __init__(self, base, on_screen=True):
        super().__init__(daemon=True)
        self.base, self.running, self.drawn, self.on_screen = base, True, [], on_screen

    def run(self):
        while self.running:
            with urlopen(f"{self.base}/state", timeout=5) as reply:
                wanted = json.load(reply)
            if not self.drawn or self.drawn[-1]["token"] != wanted["token"]:
                self.drawn.append(wanted)
                urlopen(f"{self.base}/ack?token={wanted['token']}&scene={wanted['scene']}&w=1920&h=1080"
                        f"&ready={int(self.on_screen)}").close()
            time.sleep(0.05)


class SceneTests(unittest.TestCase):
    def setUp(self):
        self.server = scene.make_server(0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        scene.SETTLE_S = 0

    def test_show_returns_after_the_page_draws_this_request_even_for_the_same_scene(self):
        page = PageSimulator(self.base)
        page.start()
        self.addCleanup(setattr, page, "running", False)
        first = scene.show(self.base, "chart", wait_s=5)
        again = scene.show(self.base, "chart", wait_s=5)
        self.assertEqual(again["shown"]["token"], first["shown"]["token"] + 1)
        self.assertEqual(scene.show(self.base, "solid:202020", wait_s=5)["shown"]["scene"], "solid:202020")

    def test_without_a_live_page_the_person_is_asked_once_then_it_times_out(self):
        prompts = []
        with self.assertRaises(TimeoutError):
            scene.show(self.base, "grey", wait_s=1, prompt=prompts.append)
        self.assertEqual(len(prompts), 1)
        self.assertIn(self.base, prompts[0])

    def test_a_scene_behind_the_overlay_or_in_a_hidden_tab_does_not_count(self):
        page = PageSimulator(self.base, on_screen=False)
        page.start()
        self.addCleanup(setattr, page, "running", False)
        prompts = []
        with self.assertRaises(TimeoutError):
            scene.show(self.base, "chart", wait_s=1, prompt=prompts.append)
        self.assertEqual(len(prompts), 1)
        self.assertIn("not on screen", prompts[0])

    def test_unknown_scenes_are_refused(self):
        with self.assertRaises(ValueError):
            scene.show(self.base, "javascript:alert(1)", wait_s=1)


class HostTests(Temp):
    def test_a_second_operation_waits_then_names_the_holder_without_its_command_lines(self):
        with hostlock.camera_lock("gp capture"):
            started = time.monotonic()
            with self.assertRaises(hostlock.Busy) as busy:
                with hostlock.camera_lock("gp get", wait_s=0.4):
                    pass
            self.assertGreaterEqual(time.monotonic() - started, 0.4)
            self.assertIn(f"gp capture since", str(busy.exception))
            self.assertIn(os.getcwd(), str(busy.exception))
            self.assertNotIn("parents", str(busy.exception))
        with hostlock.camera_lock("gp get", wait_s=0.4):
            pass

    def test_a_killed_holder_is_not_reported_as_running(self):
        holder = subprocess.Popen([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]); "
                                   "import hostlock\nwith hostlock.camera_lock('gp capture'):\n print('held', flush=True)"
                                   "; time.sleep(60)", str(scripts)],
                                  env=dict(os.environ), stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertEqual(hostlock.holder()["operation"], "gp capture")
        holder.kill()
        holder.wait()
        holder.stdout.close()
        self.assertIsNone(hostlock.holder())
        self.assertIsNone(doctor.activity()["in_progress"])

    def test_runtime_directory_must_belong_to_the_user(self):
        target = self.temp / "elsewhere"
        target.mkdir()
        link = self.temp / "link"
        link.symlink_to(target)
        os.environ["CAMUSB_RUNTIME_DIR"] = str(link)
        with self.assertRaises(PermissionError):
            hostlock.runtime_dir()

    def test_journal_keeps_recent_operations_with_their_caller(self):
        hostlock.journal({"op": "gp capture", "ok": True})
        entry = hostlock.recent()[-1]
        self.assertEqual((entry["op"], entry["pid"], entry["cwd"]), ("gp capture", os.getpid(), os.getcwd()))

    def test_doctor_reads_sysfs_only_and_explains_access_and_claims(self):
        # Like /sys/bus/usb/devices: device and interface are sibling links into the device tree.
        sysfs, tree = self.temp / "sys", self.temp / "devices"
        device, interface = tree / "2-1", tree / "2-1" / "2-1:1.0"
        interface.mkdir(parents=True)
        sysfs.mkdir()
        (sysfs / "2-1").symlink_to(device)
        (sysfs / "2-1:1.0").symlink_to(interface)
        for name, value in {"idVendor": "04b0", "idProduct": "0451", "busnum": "2", "devnum": "250",
                            "manufacturer": "NIKON", "product": "NIKON DSC Z 8", "speed": "5000"}.items():
            (device / name).write_text(value + "\n")
        for name, value in {"bInterfaceClass": "06", "bInterfaceSubClass": "01", "bInterfaceProtocol": "01",
                            "bInterfaceNumber": "00"}.items():
            (interface / name).write_text(value + "\n")
        for ep, kind, direction, size in (("ep_02", "Bulk", "out", "0400"), ("ep_81", "Bulk", "in", "0400"),
                                          ("ep_83", "Interrupt", "in", "0018")):
            (interface / ep).mkdir()
            for name, value in {"type": kind, "direction": direction, "wMaxPacketSize": size}.items():
                (interface / ep / name).write_text(value + "\n")
        (device / "serial").write_text("MUST-NOT-BE-READ\n")
        drivers = self.temp / "usbfs"
        drivers.mkdir()
        (interface / "driver").symlink_to(drivers)
        original = ptpusb.SYSFS
        ptpusb.SYSFS = sysfs
        self.addCleanup(setattr, ptpusb, "SYSFS", original)
        report = doctor.doctor()
        camera = report["cameras"][0]
        self.assertEqual((camera["usb_id"], camera["port"], camera["packet_size"]), ("04b0:0451", "2-1", 1024))
        self.assertTrue(camera["claimed"])
        self.assertIsNone(camera["kernel_driver"])
        self.assertFalse(report["ready"])
        self.assertTrue(any('ATTR{idVendor}=="04b0"' in tip for tip in report["advice"]))
        self.assertNotIn("MUST-NOT-BE-READ", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
