#!/usr/bin/env python3
"""Mock the HDHomeRun device, launch the real runner and inspect durable jobs."""
from binascii import crc32
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import fcntl
import gzip
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
from socketserver import BaseRequestHandler, ThreadingTCPServer
import struct
import subprocess
import tempfile
from threading import Lock, Thread
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
TOOLS = HERE / "fake_tools.py"
REAL_FFMPEG = shutil.which("ffmpeg")
REAL_FFPROBE = shutil.which("ffprobe")


def instant(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wait_for(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for the mocked job.")


class ControlServer(ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ControlDevice(BaseRequestHandler):
    @staticmethod
    def field(tag, value):
        size = len(value)
        length = bytes((size,)) if size < 128 else bytes(((size % 128) + 128, size // 128))
        return bytes((tag,)) + length + value

    def handle(self):
        self.request.settimeout(2)
        with self.request.makefile("rb") as source:
            header = source.read(4)
            packet_type, size = struct.unpack(">HH", header)
            assert packet_type == 4 and size < 32
            data = source.read(size)
            assert source.read(4) == crc32(header + data).to_bytes(4, "little")
        match = re.fullmatch(rb"\x03./tuner([0-9]+)/(status|lockkey|target)\x00", data)
        assert match and data[1] == len(data) - 2, "Expected a name-only, read-only request"
        index, name = int(match[1]), match[2].decode()
        config = json.loads(self.server.case.config_path.read_text())
        mode = config["tuners"][index]
        if mode == "unknown":
            payload = self.field(5, b"mock device could not read tuner status\0")
        else:
            values = {
                "status": "ch=auto:533500000 lock=dvbt ss=90 snq=100 seq=100" if mode == "busy"
                else "ch=none lock=none ss=0 snq=0 seq=0",
                "lockkey": "192.168.1.66" if mode == "locked" else "none",
                "target": "udp://192.168.1.66:1234" if mode == "target" else "none",
            }
            value = values[name].encode()
            if mode == "fragmented" and name == "status":
                value += b" extra=" + b"x" * 140
            payload = data + self.field(4, value + b"\0")
        reply = b"\x00\x05" + len(payload).to_bytes(2, "big") + payload
        checksum = crc32(reply) ^ int(mode == "bad-crc")
        reply += checksum.to_bytes(4, "little")
        try:
            if mode == "slow":
                for byte in reply[:8]:
                    self.request.sendall(bytes((byte,)))
                    time.sleep(0.65)
            elif mode == "fragmented":
                self.request.sendall(reply[:2])
                time.sleep(0.02)
                self.request.sendall(reply[2:])
            else:
                self.request.sendall(reply)
        except OSError:
            pass


class Device(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, item):
        data = json.dumps(item, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        case = self.server.case
        config = json.loads(case.config_path.read_text())
        if self.path == "/discover.json":
            if config.get("offline"):
                self.send_error(503)
                return
            self.send_json({"TunerCount": len(config["tuners"]), "DeviceID": "10ABCDEF",
                            "ModelNumber": "HDHR-MOCK", "FriendlyName": "Mock HDHomeRun",
                            "FirmwareVersion": "mock-1"})
            return
        if self.path == "/lineup.json":
            guides = [] if config.get("vanished") else [("2", "ABC / & News"), ("30.1", "SBS Édition")]
            self.send_json([{"GuideNumber": ch, "GuideName": label,
                             "URL": f"http://127.0.0.1:{self.server.server_port}/auto/v{ch}"}
                            for ch, label in guides])
            return
        match = re.fullmatch(r"/tuner([0-9]+)/v([0-9.]+)", self.path)
        if not match:
            self.send_error(404)
            return
        tuner = int(match[1])
        with case.device_lock:
            denied = tuner in case.active or case.race > 0 or config.get("external", False)
            if case.race > 0:
                case.race -= 1
            case.requests.append((tuner, match[2], time.time(), denied))
            if not denied:
                case.active.add(tuner)
                case.peak = max(case.peak, len(case.active))
        if denied:
            self.send_response(503)
            self.send_header("X-HDHomeRun-Error", "804")
            self.end_headers()
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            chunk = max(188, len(case.video) // (18 * 20 * 188) * 188)
            for offset in range(0, len(case.video), chunk):
                if offset >= 9000 and config.get("stream") == "early-eof":
                    return
                if offset >= 9000 and config.get("stream") == "stalled":
                    time.sleep(4)
                self.wfile.write(case.video[offset:offset + chunk])
                self.wfile.flush()
                time.sleep(0.05)
        except (OSError, BrokenPipeError):
            pass
        finally:
            with case.device_lock:
                case.active.discard(tuner)


@unittest.skipUnless(REAL_FFMPEG and REAL_FFPROBE and shutil.which("jq"), "requires FFmpeg, ffprobe and jq")
class HomeFreeDVRAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = subprocess.check_output([
            REAL_FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", "testsrc2=size=160x96:rate=25", "-t", "18",
            "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1",
        ], timeout=10)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="homefree_dvr test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.package = self.root / "HomeFree-DVR"
        shutil.copytree(PACKAGE / "gui", self.package / "gui",
                        ignore=shutil.ignore_patterns("gui-settings.json", ".gui-settings-*"))
        for source in (PACKAGE / "HomeFree-DVR.sh", *PACKAGE.glob("homefree_dvr*.py")):
            shutil.copy2(source, self.package)
        self.bash = self.package / "HomeFree-DVR.sh"
        self.core = self.package / "homefree_dvr.py"
        self.state = self.root / "job state"
        self.out = self.root / "TV recordings"
        self.ledger = self.out / "jobs" / "jobs.json"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for tool in ("curl", "wget", "ffmpeg", "at", "atq", "atrm", "atd", "pgrep", "systemctl"):
            (bin_dir / tool).symlink_to(TOOLS)
        self.config_path = self.root / "mock.json"
        self.config = {"tuners": ["free", "free"], "ffmpeg": REAL_FFMPEG}
        self.env = {
            **os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
            "HOMEFREE_DVR_STATE_DIR": str(self.state), "HOMEFREE_DVR_OUTPUT_DIR": str(self.out),
            "HOMEFREE_DVR_JOB_DIR": str(self.ledger.parent), "HOMEFREE_DVR_LOG_DIR": str(self.out / "logs"),
            "HOMEFREE_DVR_DEVICE": "127.0.0.1", "HOMEFREE_DVR_TZ": "Australia/Melbourne",
            "TZ": "America/Los_Angeles",
        }
        self.requests = []
        self.active = set()
        self.peak = 0
        self.race = 0
        self.device_lock = Lock()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Device)
        server.case = self
        self.config["port"] = server.server_port
        self.modify()
        Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        control = ControlServer(("127.0.0.1", 65001), ControlDevice)
        control.case = self
        Thread(target=control.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(control.server_close)
        self.addCleanup(control.shutdown)

    def modify(self, **settings):
        self.config.update(settings)
        path = self.config_path.with_suffix(".next")
        path.write_text(json.dumps(self.config))
        path.replace(self.config_path)

    def run_tv(self, *args, input_text=None, expected=0, use_json=True):
        command = [str(self.bash), *args]
        if use_json:
            command.append("--json")
        process = subprocess.run(command, input=input_text, env=self.env, text=True,
                                 capture_output=True, timeout=15, check=False)
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        body = json.loads(process.stdout) if use_json else process.stdout
        if use_json:
            self.assertEqual(body["schema_version"], 1)
            self.assertEqual(body["ok"], expected == 0)
        return body, process.stderr

    def start_gui(self):
        gui = subprocess.Popen([str(self.bash), "gui", "--no-browser"], cwd=self.root, env=self.env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def stop():
            if not gui.stdout.closed:
                if gui.poll() is None:
                    gui.send_signal(signal.SIGINT)
                gui.communicate(timeout=15)

        self.addCleanup(stop)
        self.assertTrue(select.select([gui.stdout], [], [], 5)[0], "GUI did not report its address")
        address = gui.stdout.readline().strip()
        parsed = urlsplit(address)
        self.assertEqual(parsed.hostname, "127.0.0.1")
        origin = f"http://{parsed.netloc}"

        def request(action, body=None, request_origin=origin):
            headers = {"Content-Type": "application/json", "Origin": request_origin}
            req = Request(address + f"api/{action}", json.dumps(body or {}).encode(), headers=headers)
            with urlopen(req, timeout=15) as reply:
                return json.load(reply)

        return address, request, stop

    def spec(self, start, stop, output=None, channel="2"):
        return {"channel": channel, "start": instant(start), "stop": instant(stop), "output": output}

    def schedule(self, *specs, expected=0, preview=False):
        flags = ["--preview"] if preview else []
        result, _ = self.run_tv("schedule", "--jobs-file=-", *flags, input_text=json.dumps(specs), expected=expected)
        return result

    def jobs(self):
        if not self.ledger.exists():
            return {}
        return json.loads(self.ledger.read_text())["jobs"]

    def job(self, ident):
        return self.jobs().get(ident)

    def spool(self):
        path = self.root / "mock-at.json"
        with (self.root / "mock-at.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            return json.loads(path.read_text())["jobs"] if path.exists() else {}

    def remove_registration(self, receipt):
        subprocess.run([str(self.root / "bin/atrm"), receipt], env=self.env, check=True)

    def spool_worker(self, record):
        worker = self.spool()[record["scheduler_id"]]["script"]
        env = {"PATH": "/usr/bin:/bin", "TZ": "UTC", "HOME": str(self.root)}
        return subprocess.Popen(["/bin/sh", "-c", worker], env=env, cwd="/", start_new_session=True)

    def manual_worker(self, job_id):
        return subprocess.Popen(
            [shutil.which("python3"), "-B", str(self.core), f"--state-dir={self.state}",
             f"--output-dir={self.out}", "_worker", job_id],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )

    def test_menu_allows_two_rejects_three_and_confirms_edited_path(self):
        start = time.time() + 3600
        planned = self.spec(start, start + 1800)
        second = self.spec(start + 3600, start + 5400)
        entry = ["1", planned["start"], planned["stop"], "ABC News 01.12.2026"]
        other = ["2", second["start"], second["stop"], "Original title"]
        edited = ["2", second["start"], second["stop"], "David's SBS édition"]
        inputs = ["2", "3", "2", *entry, *other, "2", *edited, "y", "6"]
        ui, _ = self.run_tv("--device=127.0.0.1", "menu", input_text="\n".join(inputs) + "\n", use_json=False)
        self.assertIn("\n".join((
            "1) Record now", "2) Schedule recordings", "3) List or cancel queued recordings",
            "4) List or cancel running recordings", "5) Refresh tuner status", "6) Exit",
        )), ui)
        self.assertIn("Tuners: total 2, free 2, busy 0, unknown 0", ui)
        self.assertIn("This session can add up to 2 jobs.", ui)
        self.assertIn("Australia/Melbourne", ui)
        self.assertIn("00:30:00", ui)
        self.assertEqual(ui.count("— queued"), 2, ui)
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(len(self.spool()), 2)
        self.assertEqual(ui.count("Preferred filename"), 3)
        self.assertEqual({Path(job["output_path"]).name for job in self.jobs().values()},
                         {"ABC News 01.12.2026.ts", "David's SBS édition.ts"})
        cli = self.schedule(planned, second, self.spec(start + 7200, start + 8000), expected=4)
        self.assertEqual(cli["error"]["code"], "batch_limit")

    def test_schedule_shortcut_leaves_no_jobs_when_cancelled(self):
        start = time.time() + 3600
        job = self.spec(start, start + 1800)
        ui, _ = self.run_tv("--schedule", "--device=127.0.0.1",
                           input_text=f"1\n1\n{job['start']}\n{job['stop']}\n\nc\n", use_json=False)
        self.assertIn("Confirm the recording windows", ui)
        self.assertFalse(self.jobs())
        self.assertFalse(self.spool())

    def test_zero_free_can_list_cancel_and_cancelled_worker_does_nothing(self):
        start = time.time() + 50
        job, = self.schedule(self.spec(start, start + 80))["jobs"]
        self.modify(tuners=["busy", "locked"])
        ui, _ = self.run_tv("--device=127.0.0.1", "menu",
                           input_text=f"2\n3\n{job['id']}\ny\n3\n5\n6\n", use_json=False)
        self.assertIn("free 0, busy 2, unknown 0", ui)
        self.assertEqual(ui.count("free 0, busy 2, unknown 0"), 4)  # Startup, cancellation, scheduling and option 5.
        self.assertIn("New recordings are unavailable", ui)
        self.assertIn(job["id"], ui)
        self.assertIn("No queued recordings to cancel.", ui)
        self.assertEqual(ui.count("Enter a queued job ID to cancel"), 1)
        self.assertIsNone(self.job(job["id"]))
        self.assertFalse(self.spool())
        self.assertEqual(self.manual_worker(job["id"]).communicate(timeout=5), ("", ""))
        self.assertEqual({path.name for path in self.out.iterdir()}, {"jobs", "logs"})
        self.assertEqual(self.requests, [])

    def test_failed_status_keeps_counts_unknown_and_timeouts_bounded(self):
        self.modify(tuners=["unknown", "target"])
        status, _ = self.run_tv("status", expected=3)
        self.assertEqual((status["device"]["free"], status["device"]["busy"], status["device"]["unknown"]), (0, 1, 1))
        self.assertIn("mock device could not read tuner status", status["device"]["tuners"][0]["reason"])
        self.modify(offline=True)
        status, _ = self.run_tv("status", expected=3)
        self.assertIsNone(status["device"]["total"])
        self.assertIsNone(status["device"]["unknown"])
        self.assertEqual(status["device"]["free"], 0)
        self.assertFalse(self.requests)
        self.modify(offline=False, tuners=["slow", "free"])
        beginning = time.monotonic()
        status, _ = self.run_tv("status", expected=3)
        self.assertLess(time.monotonic() - beginning, 6)
        self.assertEqual((status["device"]["free"], status["device"]["unknown"]), (1, 1))
        self.assertIn("timed out on TCP port 65001", status["device"]["tuners"][0]["reason"])

    def test_direct_control_accepts_fragmented_replies_and_rejects_bad_crc(self):
        self.modify(tuners=["fragmented", "bad-crc"])
        status, _ = self.run_tv("status", expected=3)
        self.assertEqual((status["device"]["total"], status["device"]["free"], status["device"]["unknown"]),
                         (2, 1, 1))
        self.assertIn("Invalid control reply CRC", status["device"]["tuners"][1]["reason"])
        self.assertEqual(self.requests, [])

    def test_wget_fallback_for_status_and_lineup(self):
        bin_dir = self.root / "bin"
        for program in ("bash", "readlink", "python3"):
            (bin_dir / program).symlink_to(shutil.which(program))
        (bin_dir / "curl").unlink()
        self.env["PATH"] = str(bin_dir)
        channels, _ = self.run_tv("channels")
        self.assertEqual(channels["channels"][0]["channel"], "2")
        status, _ = self.run_tv("status")
        self.assertEqual(status["device"]["free"], 2)

    def test_overlap_includes_existing_and_back_to_back_is_allowed(self):
        start = int(time.time()) + 3600
        first, second = self.schedule(self.spec(start, start + 1200), self.spec(start + 300, start + 1500))["jobs"]
        conflict = self.schedule(self.spec(start + 600, start + 900), expected=4)["error"]
        self.assertEqual(conflict["code"], "schedule_conflict")
        self.assertEqual({row["id"] for row in conflict["details"]["jobs"]}.intersection(self.jobs()),
                         {first["id"], second["id"]})
        self.assertEqual(conflict["details"]["from_utc"], instant(start + 600).replace("Z", ".000Z"))
        third, = self.schedule(self.spec(start + 1200, start + 1700))["jobs"]
        self.assertTrue(third["queued"])

    def test_indefinite_now_conflicts_and_menu_offers_finite_duration(self):
        self.modify(tuners=["free"])
        start = time.time() + 90
        job, = self.schedule(self.spec(start, start + 600))["jobs"]
        result, _ = self.run_tv("record-now", "--channel=2", expected=4)
        self.assertEqual(result["error"]["code"], "schedule_conflict")
        self.assertGreater(result["error"]["details"]["suggested_duration_seconds"], 0)
        self.assertIn(job["id"], result["error"]["message"])
        self.assertFalse(self.requests)
        ui, _ = self.run_tv("--device=127.0.0.1", "menu",
                            input_text="1\n1\nAfternoon news 01.12.2026\n\ny\ny\n2\ny\n6\n", use_json=False)
        self.assertIn("Preferred filename", ui)
        self.assertIn("Try a finite duration?", ui)
        self.assertIn("completed", ui)
        file = self.out / "Afternoon news 01.12.2026.ts"
        self.assertTrue(file.is_file())
        self.run_tv("record-now", "--channel=2", "--output=Afternoon news 01.12.2026", "--preview", expected=2)

    def test_active_immediate_counts_against_new_bookings(self):
        start = time.time() + 80
        booking, = self.schedule(self.spec(start, start + 90))["jobs"]
        proc = subprocess.Popen([str(self.bash), "record-now", "--channel=2", "--json"], env=self.env,
                                start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            live = wait_for(lambda: next((job for job in self.jobs().values()
                                          if job["kind"] == "immediate" and job["status"] == "recording"), None))
            conflict = self.schedule(self.spec(start, start + 60), expected=4)
            jobs = {row["id"] for row in conflict["error"]["details"]["jobs"]}
            self.assertIn(booking["id"], jobs)
            self.assertIn(live["id"], jobs)
            wait_for(lambda: Path(live["partial_path"]).stat().st_size)
        finally:
            os.killpg(proc.pid, signal.SIGINT)
            proc.communicate(timeout=6)
        self.assertEqual(proc.returncode, 0)

    def test_melbourne_overnight_and_dst_validation(self):
        year = datetime.now().year + 1
        def preview(start, stop, expected=0):
            body, _ = self.run_tv("schedule", "--channel=30.1", "--preview", f"--start={start}", f"--stop={stop}",
                                  expected=expected)
            return body
        # First Sunday in April (clock back) and October (clock forward).
        def first_sunday(month):
            return 1 + (6 - datetime(year, month, 1).weekday()) % 7
        job, = preview(f"{year}-06-21 23:50", f"{year}-06-22 00:20")["jobs"]
        self.assertEqual(job["duration_seconds"], 1800)
        self.assertTrue(job["planned_stop_local"].startswith(f"{year}-06-22 00:20"))
        april = f"{year}-04-{first_sunday(4):02}"
        october = f"{year}-10-{first_sunday(10):02}"
        self.assertIn("ambiguous", preview(f"{april} 02:15", f"{april} 03:00", 2)["error"]["message"])
        self.assertIn("does not exist", preview(f"{october} 02:15", f"{october} 03:00", 2)["error"]["message"])
        job, = preview(f"{april}T02:15+11:00", f"{april}T02:15+10:00")["jobs"]
        self.assertEqual(job["duration_seconds"], 3600)
        self.assertIn("in the future", preview("2001-01-01 10:00", "2001-01-01 11:00", 2)["error"]["message"])
        self.assertIn("Stop must be after start", preview(f"{year}-06-21 23:50", f"{year}-06-21 00:20", 2)["error"]["message"])

    def test_live_concurrent_workers_and_duplicate_claims(self):
        start = int(time.time()) + 3
        a, b = self.schedule(self.spec(start, start + 3, "first's file.ts"),
                             self.spec(start, start + 3, "second & file.ts", "30.1"))["jobs"]
        first = self.spool_worker(a)
        duplicate = self.spool_worker(a)
        second = self.spool_worker(b)
        for proc in (duplicate, first, second):
            self.assertIn(proc.wait(timeout=12), (0, 6))
        self.assertEqual(self.peak, 2)
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(item[2] >= start for item in self.requests), self.requests)
        for job in (self.job(a["id"]), self.job(b["id"])):
            self.assertEqual(job["status"], "completed", job)
            self.assertGreaterEqual(job["actual_start"], start)
            self.assertLess(abs(job["actual_stop"] - (start + 3)), 0.5)
            self.assertTrue(Path(job["output_path"]).is_file())
            log = self.out / "logs" / f"{job['id']}.log"
            self.assertEqual(Path(job["log_path"]), log)
            self.assertIn("Recording channel", log.read_text())
        ui, _ = self.run_tv("--device=127.0.0.1", "menu", input_text="3\n6\n", use_json=False)
        self.assertIn("No queued recordings to cancel.", ui)
        self.assertNotIn("Enter a queued job ID to cancel", ui)
        self.assertNotIn(a["id"], ui)
        self.assertNotIn(b["id"], ui)

    def test_late_worker_stops_on_original_end_and_expired_never_opens(self):
        start = int(time.time()) + 2
        job, expired = self.schedule(self.spec(start, start + 5, "Late news"), self.spec(start, start + 1))["jobs"]
        time.sleep(max(0, start + 1.25 - time.time()))
        worker = self.spool_worker(job)
        self.assertEqual(self.spool_worker(expired).wait(timeout=10), 6)
        self.assertEqual(worker.wait(timeout=10), 6)
        completed = self.job(job["id"])
        self.assertEqual(completed["status"], "partial", completed)
        self.assertGreaterEqual(completed["late_start_seconds"], 1)
        self.assertLess(abs(completed["actual_stop"] - (start + 5)), 0.4)
        self.assertTrue(Path(completed["partial_path"]).name.startswith("Late news."))
        self.assertTrue(Path(completed["partial_path"]).is_file())
        self.assertEqual(self.job(expired["id"])["status"], "missed")
        self.assertFalse(Path(expired["output_path"]).exists())
        self.assertFalse(Path(expired["partial_path"]).exists())
        self.assertEqual(len(self.requests), 1)
        future, = self.schedule(self.spec(start + 600, start + 660, "Upcoming news"))["jobs"]
        ui, _ = self.run_tv("--device=127.0.0.1", "menu", input_text="3\n\n6\n", use_json=False)
        self.assertIn(future["id"], ui)
        self.assertIn("Upcoming news.ts", ui)
        self.assertNotIn(job["id"], ui)
        self.assertNotIn(expired["id"], ui)
        history, _ = self.run_tv("list")
        self.assertEqual({entry["id"] for entry in history["jobs"]}, {job["id"], expired["id"], future["id"]})

    def test_tuner_race_retries_then_succeeds_and_external_owner_reports_missed(self):
        self.modify(tuners=["free"])
        start = int(time.time()) + 2
        first, = self.schedule(self.spec(start, start + 7))["jobs"]
        self.race = 1
        self.assertEqual(self.spool_worker(first).wait(timeout=14), 6)
        done = self.job(first["id"])
        self.assertEqual(done["status"], "partial", done)
        self.assertIn("X-HDHomeRun-Error 804", Path(done["log_path"]).read_text())
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(self.requests[0][3])
        self.assertFalse(self.requests[1][3])
        self.modify(external=True)
        start = int(time.time()) + 2
        retry, = self.schedule(self.spec(start, start + 3))["jobs"]
        self.assertEqual(self.spool_worker(retry).wait(timeout=10), 6)
        self.assertEqual(self.job(retry["id"])["status"], "missed")
        self.assertIn("Tuner in use", self.job(retry["id"])["reason"])
        self.assertFalse(Path(retry["output_path"]).exists())

    def test_channel_vanished_and_scheduler_offline_and_partial_submission(self):
        start = int(time.time()) + 2
        job, = self.schedule(self.spec(start, start + 20))["jobs"]
        self.modify(vanished=True)
        self.assertEqual(self.spool_worker(job).wait(timeout=8), 6)
        current = self.job(job["id"])
        self.assertEqual(current["status"], "failed")
        self.assertIn("absent from the current HDHomeRun lineup", current["reason"])
        self.assertFalse(self.requests)
        self.modify(vanished=False, daemon=False)
        fail, = self.schedule(self.spec(start + 50, start + 60), expected=5)["jobs"]
        self.assertFalse(fail["queued"])
        self.assertIn("atd is not running", fail["reason"])
        self.modify(daemon=True, fail_submission=3)
        a, b = self.schedule(self.spec(start + 60, start + 70), self.spec(start + 60, start + 70), expected=5)["jobs"]
        self.assertTrue(a["queued"])
        self.assertFalse(b["queued"])
        self.assertIn("mock at refused registration", b["reason"])

    def test_stalled_capture_finishes_with_bounded_grace(self):
        self.modify(encoder="stall-after-write")
        before = time.monotonic()
        data, _ = self.run_tv("record-now", "--channel=2", "--duration=2", expected=6)
        job = data["job"]
        self.assertLess(time.monotonic() - before, 5)
        self.assertEqual(job["status"], "partial")
        self.assertIn("shutdown grace", job["reason"])
        self.assertLess(abs(job["actual_stop"] - job["planned_stop"]), 0.4)
        self.assertTrue(Path(job["partial_path"]).is_file())
        self.assertFalse(Path(job["output_path"]).exists())

    def test_network_eof_and_disk_full_and_no_overwrite(self):
        self.modify(stream="early-eof")
        job = self.run_tv("record-now", "--channel=2", "--duration=3", expected=6)[0]["job"]
        self.assertIn("ended before the recording stop", job["reason"])
        self.modify(encoder="disk-full", stream=None)
        job = self.run_tv("record-now", "--channel=2", "--duration=4", expected=6)[0]["job"]
        self.assertEqual(job["status"], "partial")
        self.assertIn("disk/output write failed", job["reason"])
        self.assertIn("No space left on device", Path(job["log_path"]).read_text())
        self.modify(encoder=None)
        target = self.out / "protected file.ts"
        target.write_bytes(b"existing recording")
        self.run_tv("record-now", "--channel=2", "--duration=1", f"--output={target}", expected=2)
        self.assertEqual(target.read_bytes(), b"existing recording")
        target.unlink()
        proc = subprocess.Popen([str(self.bash), "record-now", "--channel=2", "--duration=3", f"--output={target}", "--json"],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(lambda: any(job["output_path"] == str(target) and job["status"] == "recording"
                             for job in self.jobs().values()))
        target.write_bytes(b"created during capture")
        output, error = proc.communicate(timeout=9)
        self.assertEqual(proc.returncode, 6, output + error)
        job = json.loads(output)["job"]
        self.assertEqual(job["status"], "partial")
        self.assertIn("Output publication failed", job["reason"])
        self.assertEqual(target.read_bytes(), b"created during capture")

    def test_legacy_four_lines_preserve_ts_and_indefinite_ctrl_c(self):
        path = self.out / "watch tonight's show.ts"
        inputs = f"127.0.0.1\n2\n{path}\n00:00:02"
        self.run_tv(input_text=inputs, use_json=False)
        stream = subprocess.check_output([REAL_FFPROBE, "-v", "error", "-show_entries",
                                          "format=format_name", "-of", "default=nw=1:nk=1", str(path)], text=True)
        self.assertEqual(stream.strip(), "mpegts")
        alternate = self.root / "Alternate video folder"
        proc = subprocess.Popen([str(self.bash), "record-now", "--channel=2", f"--output-dir={alternate}", "--json"], env=self.env,
                                start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(lambda: any(path.stat().st_size for path in alternate.glob("*.partial.ts")), seconds=6)
        os.killpg(proc.pid, signal.SIGINT)
        out, err = proc.communicate(timeout=7)
        self.assertEqual(proc.returncode, 0, out + err)
        result = json.loads(out)["job"]
        self.assertEqual(result["status"], "completed")
        self.assertTrue(Path(result["output_path"]).is_file())
        self.assertEqual(Path(result["output_path"]).parent, alternate)
        self.assertIsNone(result["planned_stop"])
        self.assertEqual(self.job(result["id"])["actual_stop"], result["actual_stop"])
        log = self.out / "logs" / f"{result['id']}.log"
        self.assertEqual(Path(result["log_path"]), log)
        self.assertIn("Recording channel", log.read_text())
        self.assertFalse((self.state / "jobs.json").exists())
        self.assertFalse((self.state / "logs").exists())
        self.assertFalse((alternate / "jobs").exists())

    def test_default_paths_and_directory_creation(self):
        self.env["HOME"] = str(self.root)
        videos_dir = self.root / "Videos"
        for setting in ("OUTPUT_DIR", "JOB_DIR", "LOG_DIR"):
            self.env.pop("HOMEFREE_DVR_" + setting, None)
        _, request, stop = self.start_gui()
        config = request("config")
        expected = {
            "output_dir": (videos_dir / "HomeFreeDVR").resolve(),
            "job_dir": (videos_dir / "HomeFree/jobs").resolve(),
            "log_dir": (videos_dir / "HomeFree/logs").resolve(),
        }
        self.assertEqual({name: Path(config[name]) for name in expected}, expected)
        stop()

        output_dir = videos_dir / "HomeFreeDVR"
        self.assertFalse(output_dir.exists())
        self.env["HOMEFREE_DVR_OUTPUT_DIR"] = str(output_dir)
        command = [shutil.which("python3"), "-B", str(self.core), "record-now", "--channel=2",
                   "--duration=2", "--output=First recording", "--json"]
        result = subprocess.run(command, env=self.env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        job = json.loads(result.stdout)["job"]
        video = output_dir / "First recording.ts"
        self.assertEqual(Path(job["output_path"]), video)
        self.assertTrue(video.is_file())
        self.assertTrue((output_dir / "jobs" / "jobs.json").is_file())
        log = output_dir / "logs" / f"{job['id']}.log"
        self.assertEqual(Path(job["log_path"]), log)
        self.assertIn("Recording channel", log.read_text())

    def test_gui_reads_launcher_defaults_before_saved_settings(self):
        for variable in ("HOMEFREE_DVR_DEVICE", "HOMEFREE_DVR_TZ", "HOMEFREE_DVR_GUIDE_SOURCE",
                         "HOMEFREE_DVR_PRE_PADDING_MINUTES", "HOMEFREE_DVR_POST_PADDING_MINUTES",
                         "TVRECORD_DEVICE", "TVRECORD_TZ", "TVRECORD_GUIDE_SOURCE"):
            self.env.pop(variable, None)
        script = self.bash.read_text()
        for variable, value in (("DEFAULT_HDHR_IP", "127.0.0.2"), ("DEFAULT_ZONE", "Pacific/Auckland"),
                                ("DEFAULT_GUIDE_SOURCE", "test-guide.xml"),
                                ("DEFAULT_PRE_PADDING_MINUTES", "4"), ("DEFAULT_POST_PADDING_MINUTES", "9")):
            script, count = re.subn(rf"(?m)^{variable}=.*$", f"{variable}={value}", script)
            self.assertEqual(count, 1)
        self.bash.write_text(script)

        _, request, stop = self.start_gui()
        config = request("config")
        self.assertEqual((config["launch_device"], config["device"]), ("127.0.0.2", "127.0.0.2"))
        self.assertEqual((config["timezone_mode"], config["timezone"]), ("Pacific/Auckland", "Pacific/Auckland"))
        self.assertEqual((config["guide_source"], config["before"], config["after"]), ("test-guide.xml", 4, 9))
        saved = request("save-settings", {**config, "device_override": "127.0.0.3", "timezone_mode": "UTC"})
        self.assertTrue(saved["ok"], saved)
        stop()

        _, request, _ = self.start_gui()
        config = request("config")
        self.assertEqual((config["launch_device"], config["device"]), ("127.0.0.2", "127.0.0.3"))
        self.assertEqual(config["timezone"], "UTC")

    def test_uses_separate_directories_for_recordings_jobs_and_logs(self):
        job_dir = self.root / "Metadata" / "TV's jobs"
        log_dir = self.root / "Diagnostics" / "TV & logs"
        self.env.update(HOMEFREE_DVR_JOB_DIR=str(job_dir), HOMEFREE_DVR_LOG_DIR=str(log_dir))
        self.ledger = job_dir / "jobs.json"

        result, _ = self.run_tv("record-now", "--channel=2", "--duration=2", "--output=Live show")
        immediate = result["job"]
        start = int(time.time()) + 4
        scheduled, cancelled = self.schedule(self.spec(start, start + 3, "Queued show"),
                                             self.spec(start + 180, start + 240))["jobs"]
        self.env["HOMEFREE_DVR_LOG_DIR"] = str(self.root / "Later logs")
        self.assertTrue(self.run_tv("cancel", cancelled["id"])[0]["deleted"])
        self.assertIn("Cancelled by the user", (log_dir / f"{cancelled['id']}.log").read_text())
        self.assertEqual(self.spool_worker(scheduled).wait(timeout=12), 0)

        for job, name in ((immediate, "Live show"), (scheduled, "Queued show")):
            record = self.job(job["id"])
            self.assertEqual(record["status"], "completed")
            video = self.out / f"{name}.ts"
            self.assertEqual(Path(record["output_path"]), video)
            self.assertTrue(video.is_file())
            log = log_dir / f"{job['id']}.log"
            self.assertEqual(Path(record["log_path"]), log)
            self.assertIn("Recording channel", log.read_text())
        self.assertEqual({path.suffix for path in self.out.iterdir()}, {".ts"})
        self.assertEqual(list((self.root / "Later logs").iterdir()), [])

    def test_uses_only_output_folders_when_previous_state_exists(self):
        start = int(time.time()) + 60
        job, = self.schedule(self.spec(start, start + 60))["jobs"]
        old_log = self.state / "logs" / f"{job['id']}.log"
        old_log.parent.mkdir()
        old_log.write_text("Previous diagnostics\n")
        ledger = json.loads(self.ledger.read_text())
        ledger["jobs"][job["id"]]["log_path"] = str(old_log)
        old_ledger = self.state / "jobs.json"
        old_contents = json.dumps(ledger)
        old_ledger.write_text(old_contents)
        self.ledger.unlink()

        listed, _ = self.run_tv("list")
        self.assertEqual(listed["jobs"], [])
        worker = subprocess.run(
            [shutil.which("python3"), "-B", str(self.core), f"--state-dir={self.state}", "_worker", job["id"]],
            env=self.env, capture_output=True, text=True, timeout=5, check=True,
        )
        self.assertEqual((worker.stdout, worker.stderr), ("", ""))
        self.assertFalse(self.ledger.exists())
        self.assertFalse(list((self.out / "logs").iterdir()))
        self.assertFalse(old_ledger.is_symlink())
        self.assertFalse(old_log.is_symlink())
        self.assertEqual(old_ledger.read_text(), old_contents)
        self.assertEqual(old_log.read_text(), "Previous diagnostics\n")
        self.assertEqual(self.requests, [])

    def test_gui_queues_padded_guide_airing_and_keeps_manual_recording(self):
        self.modify(tuners=["free"])
        start = int(time.time()) + 600
        stop = start + 1800
        xml_time = lambda instant: datetime.fromtimestamp(instant, timezone.utc).strftime("%Y%m%d%H%M%S +0000")
        guide = self.root / "Guide listings.xml.gz"
        guide.write_bytes(gzip.compress(f'''<tv>
          <channel id="abc.tv"><display-name>ANZ: ABC / &amp; News</display-name></channel>
          <programme start="{xml_time(start)}" stop="{xml_time(stop)}" channel="abc.tv">
            <title>Evening News</title><desc>News and weather.</desc>
          </programme>
        </tv>'''.encode()))
        self.env.pop("HOMEFREE_DVR_GUIDE_SOURCE", None)
        self.env["TVRECORD_GUIDE_SOURCE"] = str(guide)
        self.env["TVRECORD_DEVICE"] = self.env.pop("HOMEFREE_DVR_DEVICE")
        self.env.pop("HOMEFREE_DVR_TZ")
        self.env["TVRECORD_TZ"] = "Australia/Melbourne"
        self.env.update(HOMEFREE_DVR_PRE_PADDING_MINUTES="2", HOMEFREE_DVR_POST_PADDING_MINUTES="5")
        opened = self.root / "opened.json"
        launcher = self.root / "bin" / "xdg-open"
        launcher.write_text("#!/usr/bin/env python3\n"
                            "import json, os, sys\n"
                            "from pathlib import Path\n"
                            "Path(os.environ['HOMEFREE_DVR_TEST_OPENED']).write_text(json.dumps(sys.argv[1:]))\n")
        launcher.chmod(0o700)
        self.env["HOMEFREE_DVR_TEST_OPENED"] = str(opened)
        address, request, _ = self.start_gui()

        with urlopen(address, timeout=4) as reply:
            page = reply.read()
            self.assertIn(b"Programme guide", page)
            self.assertIn(b"Open recording", page)
            self.assertIn(b"Date and Time", page)
            self.assertIn(b"Delete recording", page)
            self.assertIn(b"Stream live", page)
            self.assertIn(b'id="manual-before" type="number" min="0" step="1" required', page)
            self.assertIn(b'id="manual-after" type="number" min="0" step="1" required', page)
            self.assertIn(b'id="review-before"', page)
            self.assertIn(b'id="review-after"', page)
        with self.assertRaises(HTTPError) as rejected:
            request("config", request_origin="http://example.test")
        self.assertEqual(rejected.exception.code, 403)

        settings = request("config")
        self.assertEqual((settings["before"], settings["after"]), (2, 5))
        self.assertEqual(settings["guide_source"], str(guide))
        self.assertEqual((settings["device"], settings["timezone"]), ("127.0.0.1", "Australia/Melbourne"))
        listings = request("guide")
        self.assertTrue(listings["ok"], listings)
        programme, = listings["programmes"]
        channel, = listings["guide_channels"]
        self.assertEqual((channel["number"], programme["title"], programme["description"]),
                         ("2", "Evening News", "News and weather."))
        manual_channel = next(item for item in request("channels")["channels"] if item["channel"] == channel["number"])
        self.assertEqual(channel["name"], manual_channel["name"])
        spec = {**self.spec(programme["start"], programme["stop"]), "programme_title": programme["title"],
                "pre_padding_minutes": settings["before"], "post_padding_minutes": settings["after"]}
        default_preview, = request("preview", spec)["jobs"]
        self.assertEqual((default_preview["planned_start"], default_preview["planned_stop"]), (start - 120, stop + 300))
        spec.update(pre_padding_minutes=0, post_padding_minutes=7)
        preview, = request("preview", spec)["jobs"]
        queued, = request("schedule", {**spec, "output": preview["output_path"]})["jobs"]
        self.assertTrue(queued["queued"], queued)
        self.assertIn(queued["scheduler_id"], self.spool())
        self.assertFalse(request("open-recording", {"id": queued["id"]})["ok"])
        self.assertFalse(request("delete-recording", {"id": queued["id"], "confirmed": True})["ok"])
        self.assertFalse(request("open-recording", {"id": "unknown", "path": str(guide)})["ok"])
        self.assertFalse(opened.exists())
        history = self.job(queued["id"])
        self.assertEqual((history["requested_start"], history["requested_stop"]), (start, stop))
        self.assertEqual((history["planned_start"], history["planned_stop"]), (start, stop + 420))
        settings = request("config")
        self.assertEqual((settings["before"], settings["after"]), (2, 5))
        self.assertIn("Evening_News", Path(history["output_path"]).name)

        conflict = request("preview", {**self.spec(stop + 360, stop + 1800), "pre_padding_minutes": 2})
        self.assertEqual(conflict["error"]["code"], "schedule_conflict")
        cancelled = request("cancel", {"id": queued["id"]})
        self.assertTrue(cancelled["ok"] and cancelled["deleted"], cancelled)
        self.assertIsNone(self.job(queued["id"]))
        self.assertNotIn(queued["scheduler_id"], self.spool())
        self.assertNotIn(queued["id"], {job["id"] for job in request("jobs")["jobs"]})
        now = int(time.time())
        airing = {**self.spec(now - 300, now + 900), "programme_title": "On now", "post_padding_minutes": 5}
        upcoming, = request("preview", airing)["jobs"]
        self.assertGreaterEqual(upcoming["planned_start"], now)
        self.assertEqual(upcoming["planned_stop"], now + 1200)

        self.assertTrue(request("record-now", {"channel": "2", "duration": "2", "output": "Direct capture"})["ok"])
        result = wait_for(lambda: request("jobs")["live"]["result"], seconds=7)
        self.assertTrue(result["ok"], result)
        recorded = self.out / "Direct capture.ts"
        self.assertTrue(recorded.is_file())
        opener_request = {"id": result["job"]["id"], "path": str(guide)}
        self.assertTrue(request("open-recording", opener_request)["ok"])
        self.assertEqual(json.loads(opened.read_text()), [str(recorded)])
        relocated = recorded.with_name("Moved capture.ts")
        recorded.rename(relocated)
        missing = request("open-recording", opener_request)
        self.assertFalse(missing["ok"], missing)
        self.assertIn("moved or removed", missing["error"]["message"])
        removal = {"id": result["job"]["id"], "confirmed": True, "path": str(guide)}
        recorded.write_bytes(relocated.read_bytes())
        original = relocated.stat()
        os.utime(recorded, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertFalse(request("delete-recording", removal)["ok"])
        self.assertTrue(recorded.is_file())
        relocated.replace(recorded)
        self.assertFalse(request("delete-recording", {**removal, "confirmed": False})["ok"])
        self.assertFalse(request("delete-recording", {**removal, "settings_revision": -1})["ok"])
        self.assertTrue(recorded.is_file())
        self.assertTrue(request("delete-recording", removal)["ok"])
        self.assertFalse(recorded.exists())
        self.assertTrue(guide.is_file())
        self.assertIsNone(self.job(removal["id"]))
        self.assertNotIn(removal["id"], {job["id"] for job in request("jobs")["jobs"]})
        self.assertIsNone(request("jobs")["live"]["result"])
        self.assertFalse(request("open-recording", opener_request)["ok"])
        recorded.write_bytes(b"New file at the same path")
        self.assertTrue(request("delete-recording", removal)["ok"])
        self.assertEqual(recorded.read_bytes(), b"New file at the same path")

    def test_gui_retries_cancellation_cleanup_without_a_second_action(self):
        _, request, _ = self.start_gui()
        start = int(time.time()) + 180
        cancelled, other = self.schedule(self.spec(start, start + 60, "Cancelled show"),
                                         self.spec(start + 120, start + 180, "Other show"))["jobs"]
        removal = {"id": cancelled["id"], "confirmed": True}
        self.assertFalse(request("delete-recording", removal)["ok"])
        self.modify(fail_remove=True)
        result = request("cancel", {"id": cancelled["id"]})
        self.assertFalse(result["deleted"])
        self.assertTrue(result["job"]["scheduler_cleanup_pending"])
        self.assertTrue(result["job"]["delete_after_cleanup"])
        self.assertEqual(result["job"]["status"], "cancelled")
        planned_file = Path(cancelled["output_path"])
        planned_file.write_bytes(b"A separate file at the planned output path")

        rejected = request("delete-recording", removal)
        self.assertFalse(rejected["ok"], rejected)
        self.assertIn("scheduler", rejected["error"]["message"])
        self.assertIsNotNone(self.job(cancelled["id"]))
        self.assertIn(cancelled["scheduler_id"], self.spool())
        self.assertEqual(self.manual_worker(cancelled["id"]).communicate(timeout=5), ("", ""))
        self.assertFalse(self.requests)
        self.modify(fail_remove=False)
        jobs = request("jobs")
        self.assertTrue(jobs["ok"], jobs)
        self.assertEqual([job["id"] for job in jobs["jobs"]], [other["id"]])
        self.assertEqual(set(self.spool()), {other["scheduler_id"]})
        self.assertEqual(list(self.jobs()), [other["id"]])
        self.assertEqual(planned_file.read_bytes(), b"A separate file at the planned output path")
        self.assertEqual(self.manual_worker(cancelled["id"]).communicate(timeout=5), ("", ""))
        self.assertFalse(self.requests)
        self.assertTrue(request("delete-recording", removal)["ok"])

    def test_gui_streams_the_current_programme_without_recording(self):
        self.modify(tuners=["free"])
        received = self.root / "player.ts"
        player = self.root / "bin" / "ffplay"
        player.write_text("#!/usr/bin/env python3\n"
                          "import os, sys\n"
                          "from pathlib import Path\n"
                          "Path(os.environ['HOMEFREE_DVR_TEST_PLAYER']).write_bytes(sys.stdin.buffer.read(188 * 40))\n")
        player.chmod(0o700)
        self.env["HOMEFREE_DVR_TEST_PLAYER"] = str(received)
        _, request, _ = self.start_gui()
        now = time.time()
        programme = {"channel": "30.1", "start": now - 60, "stop": now + 120}
        self.assertFalse(request("stream-programme", {**programme, "start": now + 60})["ok"])
        self.assertFalse(request("stream-programme", {**programme, "stop": now - 1})["ok"])
        self.assertFalse(request("stream-programme", {**programme, "channel": "999"})["ok"])
        self.modify(tuners=["busy"])
        unavailable = request("stream-programme", programme)
        self.assertEqual(unavailable["error"]["message"], "No tuner is confirmed free. All tuners are busy.")
        self.assertEqual(self.requests, [])
        self.modify(tuners=["free"])
        self.assertTrue(request("stream-programme", programme)["ok"])
        wait_for(lambda: received.is_file() and received.stat().st_size >= 188 * 40)
        self.assertEqual(received.read_bytes(), self.video[:188 * 40])
        self.assertEqual([(tuner, channel, denied) for tuner, channel, _, denied in self.requests],
                         [(0, "30.1", False)])
        wait_for(lambda: request("status")["device"]["free"] == 1)
        self.assertEqual(request("jobs")["jobs"], [])
        self.assertFalse(list(self.out.glob("*.ts")))

    def test_gui_saves_folders_and_schedules_in_the_host_timezone(self):
        self.env["HOMEFREE_DVR_TZ"] = "auto"
        self.env.pop("HOMEFREE_DVR_PRE_PADDING_MINUTES", None)
        self.env.pop("HOMEFREE_DVR_POST_PADDING_MINUTES", None)
        self.env.pop("HOMEFREE_DVR_STATE_DIR")
        self.env.update(TZ="Australia/Adelaide")
        preferences_file = self.package / "gui" / "gui-settings.json"
        _, request, stop = self.start_gui()
        default = request("config")
        self.assertEqual(json.loads(preferences_file.read_text()), {})
        self.assertTrue((self.package / "state" / "locks").is_dir())
        self.assertFalse(self.state.exists())
        self.assertEqual((default["timezone_mode"], default["timezone"]), ("auto", "Australia/Adelaide"))
        self.assertFalse(default["saved_settings"])
        self.assertEqual((default["before"], default["after"], default["manual_padding"]), (15, 30, True))
        year = datetime.now(timezone.utc).year + 1
        for month, offset in ((1, "+10:30"), (7, "+09:30")):
            start = f"{year}-{month:02d}-15 18:00"
            preview = request("preview", {"channel": "2", "start": start, "stop": f"{start[:-5]}19:00"})
            self.assertTrue(preview["ok"], preview)
            self.assertEqual(preview["jobs"][0]["planned_start_local"], f"{start}:00{offset}")

        start = int(time.time()) + 600
        existing, = request("schedule", self.spec(start, start + 600))["jobs"]
        paths = {"output_dir": str(self.root / "New storage" / "Video"), "log_dir": str(self.root / "New storage" / "Logs"),
                 "job_dir": str(self.root / "New storage" / "Queue")}
        update = {**paths, "timezone_mode": "Australia/Melbourne", "before": 3, "after": 7, "manual_padding": False}
        self.assertFalse(request("save-settings", {**update, "timezone_mode": "not/a/zone"})["ok"])
        self.assertFalse(request("save-settings", {**update, "before": -1})["ok"])
        self.assertFalse(request("save-settings", {**update, "manual_padding": "false"})["ok"])
        self.assertEqual(request("config")["settings_revision"], default["settings_revision"])
        config = request("save-settings", update)
        self.assertTrue(config["ok"], config)
        self.assertEqual(json.loads(preferences_file.read_text()), update)
        self.assertEqual(config["timezone"], "Australia/Melbourne")
        self.assertTrue(all(Path(value).is_dir() for value in paths.values()))
        self.assertEqual(request("jobs")["jobs"], [])
        self.assertEqual(self.job(existing["id"])["status"], "queued")
        self.assertIn(existing["log_path"], self.spool()[existing["scheduler_id"]]["script"])
        stale = request("schedule", {**self.spec(start + 1800, start + 2400), "settings_revision": default["settings_revision"]})
        self.assertFalse(stale["ok"], stale)

        stop()
        _, request, _ = self.start_gui()
        restored = request("config")
        self.assertEqual({key: restored[key] for key in update}, update)
        manual_start, manual_stop = start + 1800, start + 2400
        manual = self.spec(manual_start, manual_stop)
        padded = {**manual, "pre_padding_minutes": restored["before"], "post_padding_minutes": restored["after"]}
        for spec, expected in ((manual, (manual_start, manual_stop)), (padded, (manual_start - 180, manual_stop + 420))):
            job, = request("preview", spec)["jobs"]
            self.assertEqual((job["planned_start"], job["planned_stop"]), expected)
        self.assertTrue(request("record-now", {"channel": "2", "duration": "2", "output": "New destination"})["ok"])
        capture = wait_for(lambda: request("jobs")["live"]["result"], seconds=7)
        self.assertTrue(capture["ok"], capture)
        job = capture["job"]
        self.assertEqual(Path(job["output_path"]), Path(paths["output_dir"]) / "New destination.ts")
        self.assertTrue(Path(job["output_path"]).is_file())
        self.assertEqual(Path(job["log_path"]).parent, Path(paths["log_dir"]))
        self.assertTrue(Path(job["log_path"]).is_file())
        self.assertIn(job["id"], json.loads((Path(paths["job_dir"]) / "jobs.json").read_text())["jobs"])
        reset = request("save-settings", {"reset": True})
        self.assertFalse(preferences_file.exists())
        self.assertEqual(reset["job_dir"], default["job_dir"])
        self.assertEqual(reset["timezone"], default["timezone"])
        self.assertEqual((reset["before"], reset["after"], reset["manual_padding"]), (15, 30, True))
        old_jobs = request("jobs")["jobs"]
        self.assertEqual([item["id"] for item in old_jobs], [existing["id"]])

    def test_gui_runs_multiple_immediate_recordings_up_to_tuner_capacity(self):
        _, request, _ = self.start_gui()

        def start_recording(channel, title):
            return request("record-now", {"channel": channel, "duration": "", "output": title})

        def captured(title):
            for job in self.jobs().values():
                if Path(job["output_path"]).stem == title and job["status"] == "recording":
                    stage = Path(job["partial_path"])
                    if stage.exists() and stage.stat().st_size:
                        return job

        def completed_recordings():
            live = request("jobs")["live"]
            return live["updates"] if not live["active"] else None

        self.assertTrue(start_recording("2", "First")["ok"])
        first = wait_for(lambda: captured("First"), seconds=8)
        self.assertEqual(request("status")["device"]["free"], 1)
        self.assertTrue(start_recording("30.1", "Second")["ok"])
        second = wait_for(lambda: captured("Second"), seconds=8)
        self.assertEqual(request("status")["device"]["free"], 0)
        self.assertFalse(start_recording("2", "Over capacity")["ok"])
        self.assertFalse(request("stop-now")["ok"])
        self.assertEqual(set(self.jobs()), {first["id"], second["id"]})

        self.assertTrue(request("cancel", {"id": first["id"]})["ok"])
        partial = wait_for(lambda: request("jobs")["live"]["result"], seconds=8)["job"]
        self.assertEqual((partial["id"], partial["status"]), (first["id"], "partial"))
        self.assertEqual(self.job(second["id"])["status"], "recording")
        self.assertEqual(request("status")["device"]["free"], 1)
        candidates = ["Replacement", "Concurrent attempt"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda title: start_recording("2", title), candidates))
        accepted = [title for title, result in zip(candidates, results) if result["ok"]]
        self.assertEqual(len(accepted), 1, results)
        replacement = wait_for(lambda: captured(accepted[0]), seconds=8)

        for job in (second, replacement):
            self.assertTrue(request("cancel", {"id": job["id"]})["ok"])
        updates = wait_for(completed_recordings, seconds=8)
        self.assertCountEqual([update["result"]["job"]["id"] for update in updates],
                              [first["id"], second["id"], replacement["id"]])
        self.assertTrue(all(update["result"]["job"]["status"] == "partial" for update in updates))
        self.assertEqual(request("status")["device"]["free"], 2)
        self.assertEqual(self.peak, 2)

    def test_gui_cancels_running_recordings_by_id_and_keeps_their_video(self):
        address, request, _ = self.start_gui()
        with urlopen(address, timeout=4) as reply:
            self.assertIn(b'id="cancel-job"', reply.read())
        self.assertEqual(request("status")["device"]["free"], 2)
        start = int(time.time()) + 3
        scheduled, = self.schedule(self.spec(start, start + 45, "Scheduled recording"))["jobs"]
        worker = self.spool_worker(scheduled)
        try:
            self.assertTrue(request("record-now", {"channel": "30.1", "duration": "45", "output": "Live recording"})["ok"])
            live = wait_for(lambda: next((job for job in self.jobs().values() if job["kind"] == "immediate"), None))
            for job in (scheduled, live):
                stage = Path(job["partial_path"])
                wait_for(lambda: stage.exists() and stage.stat().st_size > 0, seconds=8)
            self.assertEqual(request("status")["device"]["free"], 0)

            self.run_tv("cancel", scheduled["id"], expected=8)
            self.assertFalse(request("cancel", {"id": scheduled["id"], "settings_revision": -1})["ok"])
            cancellation = request("cancel", {"id": scheduled["id"]})
            self.assertTrue(cancellation["ok"], cancellation)
            self.assertFalse(cancellation.get("deleted"))
            self.assertTrue(cancellation["job"]["cancel_requested"])
            self.assertEqual(worker.wait(timeout=8), 6)
            self.assertEqual(self.job(live["id"])["status"], "recording")
            self.assertEqual(request("status")["device"]["free"], 1)

            cancellation = request("cancel", {"id": live["id"]})
            self.assertTrue(cancellation["ok"], cancellation)
            live_result = wait_for(lambda: request("jobs")["live"]["result"], seconds=8)
            self.assertEqual(live_result["job"]["status"], "partial")
            self.assertEqual(request("status")["device"]["free"], 2)

            for original in (scheduled, live):
                job = self.job(original["id"])
                self.assertEqual(job["status"], "partial")
                self.assertEqual(job["reason"], "Cancelled by the user.")
                self.assertTrue(job["actual_start"] < job["actual_stop"] < job["planned_stop"])
                self.assertEqual(Path(job["partial_path"]).stat().st_size, job["output_bytes"])
                self.assertGreater(job["output_bytes"], 0)
                self.assertFalse(Path(job["output_path"]).exists())
                self.assertTrue(request("cancel", {"id": job["id"]})["ok"])
            # Recordings from before the file identity field was added remain deletable.
            history = json.loads(self.ledger.read_text())
            history["jobs"][live["id"]].pop("file_identity")
            self.ledger.write_text(json.dumps(history))
            removal = request("delete-recording", {"id": live["id"], "confirmed": True})
            self.assertTrue(removal["ok"], removal)
            self.assertFalse(Path(live["partial_path"]).exists())
            self.assertIsNone(self.job(live["id"]))
            self.assertIn(scheduled["id"], self.jobs())
            self.assertTrue(Path(live["log_path"]).is_file())
            self.assertTrue(Path(scheduled["partial_path"]).is_file())
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=8)

    def test_bash_lists_and_cancels_running_jobs_in_gui_and_terminal_folders(self):
        _, request, _ = self.start_gui()
        gui_jobs = self.root / "GUI jobs"
        config = {**request("config"), "job_dir": str(gui_jobs), "log_dir": str(self.root / "GUI logs")}
        self.assertTrue(request("save-settings", config)["ok"])
        self.assertTrue(request("record-now", {"channel": "2", "duration": "", "output": "GUI live"})["ok"])
        gui, = wait_for(lambda: request("jobs")["jobs"])
        terminal = subprocess.Popen(
            [str(self.bash), "record-now", "--channel=30.1", "--duration=45", "--output=Terminal live", "--json"],
            env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            cli, = wait_for(lambda: list(self.jobs().values()))
            for job in (gui, cli):
                stage = Path(job["partial_path"])
                wait_for(lambda: stage.exists() and stage.stat().st_size > 0, seconds=8)
            listed, _ = self.run_tv("list", "--running-only")
            self.assertEqual({job["id"] for job in listed["jobs"]}, {gui["id"], cli["id"]})
            self.assertIsNone(next(job for job in listed["jobs"] if job["id"] == gui["id"])["planned_stop"])
            self.assertEqual(self.run_tv("list", "--queued-only")[0]["jobs"], [])

            menu, _ = self.run_tv("--device=127.0.0.1", "menu",
                                  input_text=f"4\n{gui['id']}\ny\n6\n", use_json=False)
            self.assertIn("Enter a running job ID to cancel", menu)
            self.assertIn("Cancellation requested.", menu)
            live = wait_for(lambda: request("jobs")["live"]["result"], seconds=8)["job"]
            self.assertEqual((live["id"], live["status"]), (gui["id"], "partial"))
            self.assertGreater(Path(live["partial_path"]).stat().st_size, 0)
            self.assertEqual(self.job(cli["id"])["status"], "recording")

            cancelled, _ = self.run_tv("cancel", "--stop-running", cli["id"])
            self.assertTrue(cancelled["job"]["cancel_requested"], cancelled)
            stdout, _ = terminal.communicate(timeout=8)
            self.assertEqual(terminal.returncode, 130)
            self.assertEqual(json.loads(stdout)["job"]["status"], "partial")
            self.assertEqual(self.run_tv("list", "--running-only")[0]["jobs"], [])
        finally:
            if terminal.poll() is None:
                terminal.terminate()
            terminal.communicate(timeout=8)

    def test_confirmed_gui_restart_stops_workers_and_releases_tuner_locks(self):
        self.modify(tuners=["free", "free", "free"])
        address, request, _ = self.start_gui()
        with urlopen(address, timeout=4) as reply:
            self.assertIn(b"Stop HomeFree DVR and restart GUI", reply.read())
        original = request("config")
        self.assertTrue(request("save-settings", {**original, "before": 4})["ok"])
        start = int(time.time()) + 3
        scheduled, future = self.schedule(self.spec(start, start + 45, "Scheduled"),
                                          self.spec(start + 120, start + 180, "Future"))["jobs"]
        worker = self.spool_worker(scheduled)
        self.remove_registration(scheduled["scheduler_id"])
        sleeper = [shutil.which("python3"), "-c", "import time; time.sleep(60)", str(self.core)]
        unrelated = subprocess.Popen(sleeper, env=self.env)
        shell = subprocess.Popen(["bash", "-s", "--", str(self.bash)], stdin=subprocess.PIPE, env=self.env)
        lock_dir = self.state / "locks"
        with (lock_dir / "job-ffffffffffffffffffffffffffffffff").open("w") as job_lock:
            with (lock_dir / "tuner-10ABCDEF-2").open("w") as tuner_lock:
                for lock in (job_lock, tuner_lock):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                orphan = subprocess.Popen(sleeper, env=self.env, pass_fds=(job_lock.fileno(), tuner_lock.fileno()))
        try:
            self.assertTrue(request("record-now", {"channel": "30.1", "duration": "45", "output": "GUI live"})["ok"])
            live = wait_for(lambda: next((job for job in self.jobs().values() if job["kind"] == "immediate"), None))
            for job in (scheduled, live):
                stage = Path(job["partial_path"])
                wait_for(lambda: stage.exists() and stage.stat().st_size > 0, seconds=8)
            self.assertFalse(request("restart")["ok"])
            self.assertEqual(request("config")["gui_instance"], original["gui_instance"])
            self.assertIsNone(worker.poll())
            self.assertIsNone(orphan.poll())

            response = request("restart", {"confirmed": True})
            self.assertTrue(response["ok"], response)
            self.assertEqual(worker.wait(timeout=5), 6)
            self.assertEqual(orphan.wait(timeout=5), -signal.SIGKILL)
            self.assertIsNone(unrelated.poll())
            self.assertIsNone(shell.poll())

            def restarted():
                try:
                    config = request("config")
                except OSError:
                    return None
                if config["gui_instance"] != original["gui_instance"]:
                    return config

            self.assertEqual(wait_for(restarted)["before"], 4)
            jobs = {job["id"]: job for job in request("jobs")["jobs"]}
            self.assertFalse(request("jobs")["live"]["active"])
            self.assertEqual(jobs[future["id"]]["status"], "queued")
            self.assertIn(future["scheduler_id"], self.spool())
            for job in (scheduled, live):
                partial = jobs[job["id"]]
                self.assertEqual(partial["status"], "partial", partial)
                self.assertGreater(Path(partial["partial_path"]).stat().st_size, 0)
            wait_for(lambda: not self.active)
            self.assertEqual(request("status")["device"]["free"], 3)
        finally:
            for process in (worker, orphan, unrelated, shell):
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=8)
            shell.stdin.close()

    def test_recovery_adopts_missing_receipt_requeues_and_cleans_cancelled(self):
        start = int(time.time()) + 90
        self.modify(lost_receipt=1)
        job, = self.schedule(self.spec(start, start + 60))["jobs"]
        self.assertEqual(job["scheduler_id"], "1")
        self.assertEqual(self.spool()["1"]["timezone"], "UTC")
        self.assertEqual(self.spool()["1"]["args"][-1],
                         datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d%H%M.%S"))
        self.remove_registration("1")
        after, _ = self.run_tv("recover")
        self.assertEqual(after["jobs"][0]["id"], job["id"])
        receipt = after["jobs"][0]["scheduler_id"]
        self.assertNotEqual(receipt, "1")
        self.modify(fail_remove=True)
        cancelled = self.run_tv("cancel", job["id"])[0]["job"]
        self.assertTrue(cancelled["scheduler_cleanup_pending"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIn(receipt, self.spool())
        self.modify(fail_remove=False)
        self.assertEqual(self.run_tv("recover")[0]["jobs"], [])
        self.assertIsNone(self.job(job["id"]))
        self.assertFalse(self.spool())

    def test_crash_after_at_registration_adopts_exact_marker(self):
        start = int(time.time()) + 90
        self.modify(slow_receipt=1)
        proc = subprocess.Popen([str(self.bash), "schedule", "--channel=2", f"--start={instant(start)}",
                                 f"--stop={instant(start + 60)}", "--json"],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(lambda: self.spool().get("1"))
        proc.kill()
        proc.communicate(timeout=7)
        pending, = self.jobs().values()
        self.assertEqual(pending["status"], "submitting")
        resumed = self.run_tv("list")[0]["jobs"][0]
        self.assertEqual(resumed["scheduler_id"], "1")
        self.assertEqual(resumed["status"], "queued")
        self.assertEqual(len(self.spool()), 1)

    def test_worker_kill_releases_device_and_marks_partial(self):
        self.modify(tuners=["free"])
        start = int(time.time()) + 2
        job, = self.schedule(self.spec(start, start + 15))["jobs"]
        proc = self.manual_worker(job["id"])
        wait_for(lambda: Path(job["partial_path"]).exists() and Path(job["partial_path"]).stat().st_size > 0)
        proc.kill()
        proc.communicate(timeout=5)
        repaired = wait_for(lambda: next((item for item in self.run_tv("list")[0]["jobs"]
                                           if item["status"] == "partial"), None))
        self.assertIn("worker was interrupted", repaired["reason"])
        self.assertIsNone(repaired["actual_stop"])
        self.assertFalse(Path(repaired["output_path"]).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
