"""Local browser interface for the existing HomeFree DVR commands."""
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Lock, Thread
import time
import webbrowser

from homefree_dvr import (CORE, DEFAULT_STATE_DIR, GUI_SETTINGS, HDHomeRun, JobStore, TVError,
                          VERSION, app_env, check_path_text, dependency, get_channel, named_zone, padding_minutes,
                          read_gui_settings, read_launch_defaults, recording_identity, require_free, same_file,
                          sync_directory)
from homefree_dvr_at import AtScheduler, PREVIOUS_APP_ID, SchedulerError
from homefree_dvr_capture import DRAIN_LIMIT, StreamError, open_source, terminate
from homefree_dvr_guide import GuideError, GuideSource, expand_hdhomerun_xmltv_channels, is_melbourne_lineup, match_channels
from homefree_dvr_processes import stop_homefree_dvr


WEB = GUI_SETTINGS.parent
STATIC = {
    "": ("index.html", "text/html"),
    "app.js": ("app.js", "text/javascript"),
    "style.css": ("style.css", "text/css"),
}
FOLDERS = {"output_dir": "Recording folder", "log_dir": "Log folder", "job_dir": "Job folder"}
PADDING = ("before", "after", "manual_padding")
RECORDING_FILES = {"completed": "output_path", "partial": "partial_path"}
RESTART_ENV = "_HOMEFREE_DVR_GUI_RESTART"


class GuiError(Exception):
    pass


def host_timezone():
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(str(Path("/etc/localtime").resolve(strict=True)))
    except (OSError, RuntimeError):
        pass
    try:
        candidates.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        pass
    for candidate in candidates:
        name = candidate.split("/zoneinfo/", 1)[-1].removeprefix("posix/").removeprefix("right/")
        if name and not name.startswith("/"):
            try:
                return named_zone(name).key
            except TVError:
                continue
    return named_zone(read_launch_defaults()["TZ"]).key


def resolve_preferences(values, defaults):
    if not isinstance(values, dict):
        raise GuiError("Expected recording settings.")
    device_override = values.get("device_override", defaults.get("device_override", ""))
    if not isinstance(device_override, str):
        raise GuiError("Enter an IPv4 address or a hostname for the HDHomeRun.")
    device_override = device_override.strip()
    if device_override:
        HDHomeRun(device_override)
    folders = {}
    for key, label in FOLDERS.items():
        value = values.get(key)
        if not isinstance(value, str) or not value.strip():
            raise GuiError(f"Enter a path for the {label.lower()}.")
        try:
            folder = Path(check_path_text(value)).expanduser().resolve()
            folders[key] = str(check_path_text(folder))
        except (OSError, RuntimeError, ValueError, TVError) as exc:
            raise GuiError(f"{label}: {exc}") from None
    mode = values.get("timezone_mode")
    if not isinstance(mode, str) or not mode.strip():
        raise GuiError("Enter auto or an IANA timezone such as Australia/Melbourne.")
    mode = mode.strip()
    if mode.casefold() == "auto":
        mode = "auto"
    zone = host_timezone() if mode == "auto" else named_zone(mode).key
    before = padding_minutes(values.get("before", defaults["before"]))
    after = padding_minutes(values.get("after", defaults["after"]))
    manual_padding = values.get("manual_padding", defaults["manual_padding"])
    if type(manual_padding) is not bool:
        raise GuiError("Choose whether to apply padding to manual schedules by default.")
    return {**folders, "timezone_mode": mode, "timezone": zone, "before": before,
            "after": after, "manual_padding": manual_padding, "device_override": device_override}


def command_result(stdout, stderr):
    try:
        return json.loads(stdout)
    except ValueError:
        return {"ok": False, "error": {"message": stderr.strip() or "HomeFree DVR stopped before returning a result."}}


def recording_path(job):
    field = RECORDING_FILES.get(job["status"])
    if field is None:
        raise GuiError("Select a completed or partial recording.")
    path = Path(check_path_text(job[field]))
    if not path.is_absolute() or path.suffix.lower() != ".ts":
        raise GuiError("The job does not contain a valid recording file path.")
    return path


class Recorder:
    def __init__(self, args):
        self.guide = GuideSource()
        self.guide_lineup = {}
        defaults = read_launch_defaults()
        padding_defaults = {
            "before": padding_minutes(app_env("PRE_PADDING_MINUTES") or defaults["PRE_PADDING_MINUTES"]),
            "after": padding_minutes(app_env("POST_PADDING_MINUTES") or defaults["POST_PADDING_MINUTES"]),
            "manual_padding": True,
        }
        self.defaults = resolve_preferences({**{key: str(getattr(args, key)) for key in FOLDERS},
                                             "timezone_mode": args.timezone}, padding_defaults)
        self.state_dir = JobStore(args.state_dir, Path(self.defaults["job_dir"]), Path(self.defaults["log_dir"])).root
        self.settings = {
            "launch_device": args.device,
            "guide_source": app_env("GUIDE_SOURCE")
            or os.environ.get(f"{PREVIOUS_APP_ID.upper()}_GUIDE_SOURCE") or defaults["GUIDE_SOURCE"],
        }
        self.preferences_path = GUI_SETTINGS
        self.settings_lock = Lock()
        self.settings_revision = 0
        self.settings_warning = ""
        self.preferences = self.defaults
        try:
            try:
                with self.preferences_path.open("x", encoding="utf-8") as handle:
                    handle.write("{}\n")
            except FileExistsError:
                values = read_gui_settings(self.preferences_path, self.state_dir)
                if values:
                    self.preferences = resolve_preferences(values, self.defaults)
        except (GuiError, TVError, OSError, ValueError, RuntimeError, TypeError):
            self.settings_warning = "Saved settings could not be loaded. The launch settings are in use."
        self.saved_settings = self.preferences is not self.defaults
        self.device = HDHomeRun(self.preferences["device_override"] or args.device)
        self.command = [sys.executable, "-B", str(CORE), f"--device={self.device.address}",
                        f"--state-dir={self.state_dir}", "--json"]
        self.live_lock = Lock()
        self.live_processes = {}
        self.live_updates = deque(maxlen=64)
        self.live_sequence = 0
        self.live_result = None
        self.player_process = None
        self.restarting = False
        self.gui_instance = secrets.token_urlsafe(12)

    def config(self):
        return {"ok": True, **self.settings, **self.preferences, "device": self.device.address,
                "settings_revision": self.settings_revision,
                "settings_warning": self.settings_warning, "saved_settings": self.saved_settings,
                "gui_instance": self.gui_instance}

    def save_settings(self, data):
        reset = data.get("reset") is True
        with self.settings_lock:
            preferences = resolve_preferences(self.defaults if reset else data, self.preferences)
            if reset:
                self.preferences_path.unlink(missing_ok=True)
                sync_directory(self.preferences_path.parent)
            else:
                for key, label in FOLDERS.items():
                    folder = Path(preferences[key])
                    try:
                        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                        if not os.access(folder, os.W_OK | os.X_OK):
                            raise PermissionError("Select a writable folder.")
                    except OSError as exc:
                        raise GuiError(f"{label}: {exc}") from None
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.preferences_path.parent,
                                                 prefix=".gui-settings-", delete=False) as handle:
                    temporary = Path(handle.name)
                    try:
                        values = {key: preferences[key] for key in (*FOLDERS, "timezone_mode", *PADDING)}
                        if preferences["device_override"]:
                            values["device_override"] = preferences["device_override"]
                        if self.state_dir != DEFAULT_STATE_DIR.resolve():
                            state_dir = self.state_dir
                            if state_dir.is_relative_to(CORE.parent):
                                state_dir = state_dir.relative_to(CORE.parent)
                            values["state_dir"] = str(state_dir)
                        json.dump(values, handle, ensure_ascii=False, indent=2)
                        handle.write("\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                        os.replace(temporary, self.preferences_path)
                        sync_directory(self.preferences_path.parent)
                    finally:
                        temporary.unlink(missing_ok=True)
            self.preferences = preferences
            self.saved_settings = not reset
            self.settings_warning = ""
            self.settings_revision += 1
            return self.config()

    def subprocess_config(self, preferences, *args):
        command = [*self.command, f"--timezone={preferences['timezone']}", f"--output-dir={preferences['output_dir']}", *args]
        env = {**os.environ, "HOMEFREE_DVR_OUTPUT_DIR": preferences["output_dir"],
               "HOMEFREE_DVR_JOB_DIR": preferences["job_dir"], "HOMEFREE_DVR_LOG_DIR": preferences["log_dir"]}
        return command, env

    def run(self, preferences, *args, data=None):
        command, env = self.subprocess_config(preferences, *args)
        try:
            result = subprocess.run(command, env=env, input=json.dumps(data) if data is not None else None,
                                    text=True, capture_output=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            raise GuiError("The recorder timed out. Check Recordings before retrying.") from None
        return command_result(result.stdout, result.stderr)

    def load_guide(self, source, *, refresh=False):
        if not isinstance(source, str) or not source.strip():
            raise GuiError("Enter hdhomerun, a local XMLTV filename or an XMLTV URL.")
        source = source.strip()
        vendor = source.casefold() == "hdhomerun"
        warnings = []
        try:
            lineup = self.device.lineup()
        except TVError:
            lineup = self.guide_lineup
            warnings.append("Showing the last loaded channel lineup. Refresh to check the HDHomeRun again."
                            if lineup else "The HDHomeRun channel lineup is unavailable.")
        else:
            self.guide_lineup = lineup
        lineup_channels = list(lineup.values())
        try:
            channels, programmes, skipped = self.guide.load(self.device, source, refresh=refresh)
        except (GuideError, TVError) as exc:
            if not vendor:
                return {"ok": False, "error": {"message": str(exc)}, "lineup": lineup_channels}
            channels, programmes, skipped = self.guide.cached or ({}, [], 0)
            now = time.time()
            if any(programme["stop"] > now for programme in programmes):
                warnings.append(f"Showing previously downloaded listings because the guide refresh failed. {exc}")
            else:
                warnings.append(f"Guide-wide browsing and search are limited. {exc}")
        now = time.time()
        upcoming = [programme for programme in programmes if programme["stop"] > now]
        used_channels = {programme["guide_channel"] for programme in upcoming}
        listing_channels = {key: labels for key, labels in channels.items() if key in used_channels}
        if vendor:
            matches, upcoming = expand_hdhomerun_xmltv_channels(listing_channels, upcoming, lineup)
        else:
            matches = match_channels(listing_channels, lineup)
        return {"ok": True, "programmes": upcoming, "guide_channels": matches,
                "lineup": lineup_channels, "skipped": skipped, "warning": " ".join(warnings),
                "melbourne_fallback": vendor and is_melbourne_lineup(lineup)}

    def open_recording(self, preferences, job_id):
        store = JobStore(self.state_dir, Path(preferences["job_dir"]), Path(preferences["log_dir"]))
        with store.transaction() as jobs:
            job = jobs.get(job_id)
        if job is None:
            raise GuiError("This recording is absent from the current job folder.")
        if job.get("file_deleted"):
            raise GuiError("The recording file was deleted.")
        path = recording_path(job)
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            raise GuiError("The recording file has been moved or removed.") from None
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise GuiError("The recording file is unavailable or empty.")
        opener = shutil.which("xdg-open")
        if not opener:
            raise GuiError("Install xdg-utils to open recordings from the desktop.")
        process = subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            status = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            Thread(target=process.wait, daemon=True).start()
        else:
            if status:
                raise GuiError("The desktop could not open the recording. Set a default video player for MPEG-TS files.")
        return {"ok": True}

    def delete_recording(self, preferences, job_id):
        store = JobStore(self.state_dir, Path(preferences["job_dir"]), Path(preferences["log_dir"]))
        with store.transaction() as jobs:
            job = jobs.get(job_id)
            if job is None:
                return {"ok": True}
            if (job["kind"] == "scheduled" and job["status"] == "cancelled"
                    and job.get("actual_start") is None and job.get("output_bytes", 0) == 0):
                if job.get("cleanup_pending"):
                    try:
                        AtScheduler(store.root).remove_job_registrations(job_id)
                    except SchedulerError as exc:
                        raise GuiError(f"Could not remove the cancelled job from the scheduler. {exc}") from None
            elif not job.get("file_deleted"):
                path = recording_path(job)
                if path.parent.resolve() != path.parent:
                    raise GuiError("The recording folder has changed. The file was left in place.")
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISREG(info.st_mode) or info.st_size != job["output_bytes"]:
                        raise GuiError("The recording file has changed. The file was left in place.")
                    identity = job.get("file_identity")
                    if identity is None:
                        # Older recordings have byte counts and capture times, but no file identity.
                        start = int(job["actual_start"] or job["created_at"])
                        stop = job["actual_stop"]
                        matches = info.st_mtime >= start and (stop is None or info.st_mtime <= stop + DRAIN_LIMIT + 1)
                        if job["status"] == "completed" and matches:
                            matches = not any(
                                other["status"] == "completed" and not other.get("file_deleted")
                                and other["output_path"] == str(path) and other["created_at"] > job["created_at"]
                                for other in jobs.values()
                            )
                    else:
                        matches = recording_identity(info) == identity
                    if not matches:
                        raise GuiError("The recording file has changed. The file was left in place.")
                    if job["status"] == "completed":
                        stage = Path(job["partial_path"])
                        if same_file(stage, path):
                            stage.unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                    sync_directory(path.parent)
            del jobs[job_id]
            store.save(jobs)
        with self.live_lock:
            self.live_updates = deque((update for update in self.live_updates
                                       if update["result"].get("job", {}).get("id") != job_id), maxlen=64)
            if self.live_result and self.live_result.get("job", {}).get("id") == job_id:
                self.live_result = None
        return {"ok": True}

    def stream_programme(self, data, preferences):
        start, stop = data.get("start"), data.get("stop")
        if (type(start) not in (int, float) or type(stop) not in (int, float)
                or not start <= time.time() < stop < float("inf")):
            raise GuiError("Choose a programme that is currently on air.")
        ffplay = dependency("ffplay")
        store = JobStore(self.state_dir, Path(preferences["job_dir"]), Path(preferences["log_dir"]))
        limit = min(stop, time.time() + 12)
        probe = self.device.status(store, limit)
        require_free(probe)
        channel = get_channel(self.device.lineup(limit), data.get("channel"))
        with self.live_lock:
            if self.restarting:
                raise GuiError("HomeFree DVR is restarting.")
            if self.player_process is not None:
                raise GuiError("Close the desktop live player before starting another stream.")
            error = "The available tuner was taken. Try again or refresh tuner status."
            for tuner in probe["tuners"]:
                if tuner["state"] != "free":
                    continue
                index = tuner["index"]
                with store.tuner_lease(probe["device_id"], index) as lease:
                    if lease is None:
                        continue
                    port, target = self.device.stream_target(channel, index)
                    try:
                        source = open_source(probe["ip"], port, target, subprocess.DEVNULL, (lease,), limit, lambda: False)
                    except StreamError as exc:
                        if not exc.retry:
                            raise GuiError(str(exc)) from None
                        error = str(exc)
                        continue
                    try:
                        source.arm(stop)
                        player = subprocess.Popen(
                            [ffplay, "-autoexit", "-sn", "-loglevel", "error", "-f", "mpegts", "-probesize", "1000000",
                             "-analyzeduration", "1500000", "-window_title", f"HomeFree DVR · {channel['name']}", "-i", "pipe:0"],
                            stdin=source.process.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                    except BrokenPipeError:
                        source.close()
                        raise GuiError("The HDHomeRun stream closed before playback started.") from None
                    except OSError:
                        source.close()
                        raise
                    source.process.stdout.close()
                    try:
                        status = player.wait(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        self.player_process = player
                        Thread(target=self.collect_player, args=(player, source), daemon=True).start()
                    else:
                        source.close()
                        if status:
                            raise GuiError("The live player could not open. Check FFplay on the recording host.")
                    return {"ok": True}
            raise GuiError(error)

    def collect_player(self, player, source):
        player.wait()
        source.close()
        with self.live_lock:
            self.player_process = None

    def stop_player(self):
        with self.live_lock:
            terminate(self.player_process)

    def live_status(self):
        with self.live_lock:
            return {"active": bool(self.live_processes), "updates": list(self.live_updates), "result": self.live_result}

    def starting_recordings(self):
        # Tuner status accounts for workers that have already begun recording.
        active_outputs = {}
        starting = 0
        for process, (store, output) in self.live_processes.items():
            if process.poll() is not None:
                continue
            if store.filename not in active_outputs:
                active_outputs[store.filename] = {job["output_path"] for job in store.read_jobs().values()
                                                  if job["status"] in {"recording", "finalizing"}}
            if output not in active_outputs[store.filename]:
                starting += 1
        return starting

    def start_live(self, body, preferences):
        channel, duration, output = (body.get(key, "") for key in ("channel", "duration", "output"))
        if not all(isinstance(value, str) for value in (channel, duration, output)):
            raise GuiError("Channel, duration and filename must be text values.")
        args = ["record-now", f"--channel={channel}", f"--duration={duration}", f"--output={output}"]
        preview = self.run(preferences, *args, "--preview")
        if not preview.get("ok"):
            return preview
        output = preview["job"]["output_path"]
        store = JobStore(self.state_dir, Path(preferences["job_dir"]), Path(preferences["log_dir"]))
        with self.live_lock:
            if self.restarting:
                raise GuiError("HomeFree DVR is restarting.")
            if any(path == output and process.poll() is None
                   for process, (_, path) in self.live_processes.items()):
                raise GuiError("Another recording is already using this output filename.")
            starting = self.starting_recordings()
            probe = self.device.status(store)
            require_free(probe)
            if starting >= probe["free"]:
                raise GuiError("The remaining free tuners are being assigned to recordings that are starting.")
            args[-1] = f"--output={output}"
            command, env = self.subprocess_config(preferences, *args)
            process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            self.live_processes[process] = (store, output)
            self.live_result = None
        Thread(target=self.collect_live, args=(process,), daemon=True).start()
        return {"ok": True}

    def collect_live(self, process):
        stdout, stderr = process.communicate()
        with self.live_lock:
            self.live_sequence += 1
            self.live_result = command_result(stdout, stderr)
            self.live_updates.append({"sequence": self.live_sequence, "result": self.live_result})
            self.live_processes.pop(process)

    def stop_live(self, *, only_one=False):
        with self.live_lock:
            processes = [process for process in self.live_processes if process.poll() is None]
            if only_one and len(processes) > 1:
                raise GuiError("Select the recording to stop in Recordings.")
            for process in processes:
                process.send_signal(signal.SIGINT)
        return processes

    def restart(self, data):
        if data.get("confirmed") is not True:
            raise GuiError("Confirm that running recordings will be interrupted.")
        with self.live_lock:
            if self.restarting:
                raise GuiError("HomeFree DVR is already restarting.")
            self.restarting = True
        try:
            self.stop_player()
            stop_homefree_dvr(self.state_dir / "locks")
        except OSError:
            with self.live_lock:
                self.restarting = False
            raise
        return {"ok": True, "gui_instance": self.gui_instance}

    def handle(self, action, data):
        if action == "restart":
            return self.restart(data)
        if self.restarting and action != "config":
            raise GuiError("HomeFree DVR is restarting.")
        if action == "save-settings":
            return self.save_settings(data)
        with self.settings_lock:
            if action == "config":
                return self.config()
            preferences, revision = self.preferences, self.settings_revision
        if action in ("status", "channels"):
            return self.run(preferences, action)
        if action == "guide":
            return self.load_guide(data.get("source", self.settings["guide_source"]), refresh=data.get("refresh") is True)
        if action == "guide-window":
            channels, programmes = self.guide.load_window(self.device, data.get("start"))
            return {"ok": True, "guide_channels": channels, "programmes": programmes}
        if action == "guide-melbourne":
            lineup = self.guide_lineup or self.device.lineup()
            channels, programmes = self.guide.load_melbourne_window(lineup, data.get("start"), time.time())
            return {"ok": True, "guide_channels": channels, "programmes": programmes}
        if action == "jobs":
            return {**self.run(preferences, "list"), "live": self.live_status(), "settings_revision": revision}
        if action in ("preview", "schedule"):
            if data.get("settings_revision", revision) != revision:
                raise GuiError("Settings changed. Review the recording again before queuing it.")
            flags = ["--preview"] if action == "preview" else []
            return {**self.run(preferences, "schedule", "--jobs-file=-", *flags, data=[data]), "settings_revision": revision}
        if action == "cancel":
            job_id = data.get("id")
            if not isinstance(job_id, str) or not job_id or data.get("settings_revision", revision) != revision:
                raise GuiError("Select a recording in the current Recordings list.")
            return self.run(preferences, "cancel", "--stop-running", "--", job_id)
        if action in ("open-recording", "delete-recording"):
            job_id = data.get("id")
            if not isinstance(job_id, str) or not job_id or data.get("settings_revision", revision) != revision:
                raise GuiError("Select a recording in the current Recordings list.")
            if action == "delete-recording":
                if data.get("confirmed") is not True:
                    raise GuiError("Confirm that this entry should be deleted.")
                return self.delete_recording(preferences, job_id)
            return self.open_recording(preferences, job_id)
        if action == "stream-programme":
            return self.stream_programme(data, preferences)
        if action == "record-now":
            return self.start_live(data, preferences)
        if action == "stop-now":
            self.stop_live(only_one=True)
            return {"ok": True}
        raise GuiError("Unknown recorder action.")


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, *_args):
        pass

    def route(self):
        if self.headers.get("Host") != self.server.address or not self.path.startswith(self.server.prefix):
            return None
        return self.path[len(self.server.prefix):]

    def send_bytes(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        asset = STATIC.get(self.route())
        if asset is None:
            self.send_error(404)
            return
        name, content_type = asset
        self.send_bytes((WEB / name).read_bytes(), content_type)

    def do_POST(self):
        route = self.route()
        if route is None or not route.startswith("api/"):
            self.send_error(404)
            return
        if self.headers.get("Origin") != f"http://{self.server.address}":
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 65536:
                raise ValueError
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError
        except (ValueError, OSError, RecursionError):
            self.send_error(400, "Expected a JSON object")
            return
        action = route[4:]
        try:
            response = self.server.recorder.handle(action, request)
        except (GuideError, GuiError, TVError, OSError) as exc:
            response = {"ok": False, "error": {"message": str(exc)}}
        try:
            self.send_bytes(json.dumps(response, ensure_ascii=True).encode("ascii"), "application/json")
        finally:
            if action == "restart" and response.get("ok"):
                self.server.shutdown()


def serve(args):
    if not WEB.joinpath("index.html").is_file():
        print("HomeFree DVR: The gui folder is missing. Extract all files from HomeFree-DVR.zip.", file=sys.stderr)
        return 7
    try:
        recorder = Recorder(args)
    except TVError as exc:
        print(f"HomeFree DVR: {exc}", file=sys.stderr)
        return exc.status
    except GuiError as exc:
        print(f"HomeFree DVR: {exc}", file=sys.stderr)
        return 2
    previous_address = os.environ.pop(RESTART_ENV, "")
    port, _, prefix = previous_address.partition(":")
    restart = False
    with ThreadingHTTPServer(("127.0.0.1", int(port) if port else 0), Handler) as server:
        server.recorder = recorder
        server.address = f"127.0.0.1:{server.server_port}"
        server.prefix = prefix or f"/{secrets.token_urlsafe(24)}/"
        address = f"http://{server.address}{server.prefix}"
        if not previous_address:
            if getattr(args, "json", False):
                print(json.dumps({"schema_version": VERSION, "command": "gui", "ok": True, "address": address}), flush=True)
            else:
                print(address, flush=True)
            if not args.no_browser:
                Thread(target=webbrowser.open, args=(address,), daemon=True).start()
        try:
            server.serve_forever()
            restart = recorder.restarting
        except KeyboardInterrupt:
            pass
        finally:
            recorder.stop_player()
            deadline = time.monotonic() + 12
            for process in recorder.stop_live():
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    print("HomeFree DVR: The immediate recording is still shutting down.", file=sys.stderr)
    if restart:
        env = {**os.environ, RESTART_ENV: f"{server.server_port}:{server.prefix}"}
        os.execve(sys.executable, [sys.executable, "-B", str(CORE), *sys.argv[1:]], env)
    return 0
