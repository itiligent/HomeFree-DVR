"""HomeFree DVR command interface and durable recording lifecycle."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homefree_dvr_at import AtScheduler, PREVIOUS_APP_ID, SchedulerError
from homefree_dvr_capture import StreamError, copy_stream, log_note, open_source
from homefree_dvr_control import ControlError, read_tuner_field

VERSION = 1
CORE = Path(__file__).resolve()
DEFAULT_STATE_DIR = CORE.with_name("state")
GUI_SETTINGS = CORE.with_name("gui") / "gui-settings.json"
PENDING = {"submitting", "queued"}
RUNNING = {"starting", "recording"}
CAPTURING = RUNNING | {"finalizing"}
RESERVED = PENDING | RUNNING
CANCELLED_REASON = "Cancelled by the user."
TUNER_WAIT = 60
TUNER_RETRY = 2
JOB_ID = re.compile(r"[0-9a-f]{32}")
CONTROL_TEXT = re.compile(r"[\x00-\x1f\x7f]")


class TVError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details

    def payload(self):
        return {"code": self.code, "message": str(self), "details": self.details}


def invalid(message, **details):
    return TVError(2, "invalid_input", message, **details)


def state_error(message):
    return TVError(7, "local_error", message)


def device_error(message):
    return TVError(3, "device_error", message)


def dependency(name):
    program = shutil.which(name)
    if not program:
        raise state_error(f"Missing dependency: {name}. See the setup instructions.")
    # Keep an absolute executable path even if PATH includes a relative entry.
    return os.path.abspath(program)


def check_path_text(path):
    if CONTROL_TEXT.search(os.fspath(path)):
        raise invalid("Paths may contain spaces but must not contain control characters.")
    return path


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def file_lock(path, wait=True):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        # Closing, without LOCK_UN, lets child processes retain their inherited lease.
        os.close(fd)


class JobStore:
    def __init__(self, path, job_dir, log_dir):
        self.root = check_path_text(Path(path).expanduser().resolve())
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        permissions = self.root.stat()
        if permissions.st_uid != os.geteuid() or permissions.st_mode & 0o022:
            raise state_error(f"State directory must be owned by you and writable only by you: {self.root}")
        self.lock_dir = self.root / "locks"
        self.lock_dir.mkdir(mode=0o700, exist_ok=True)
        self.filename = check_path_text(job_dir.resolve()) / "jobs.json"
        self.log_dir = check_path_text(log_dir.resolve())

    @contextmanager
    def transaction(self):
        with file_lock(self.lock_dir / "store"):
            self.filename.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            yield self.read_jobs()

    def read_jobs(self):
        # Atomic replacement gives running workers a complete snapshot without waiting for a writer.
        try:
            with self.filename.open(encoding="utf-8") as handle:
                ledger = json.load(handle)
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise state_error(f"Cannot read the recording job store {self.filename}: {exc}") from exc
        if not isinstance(ledger, dict) or ledger.get("schema_version") != VERSION:
            raise state_error(f"Unsupported job store schema in {self.filename}.")
        if not isinstance(ledger.get("jobs"), dict):
            raise state_error(f"Invalid job entries in {self.filename}.")
        return ledger["jobs"]

    def save(self, jobs):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.filename.parent, prefix=".jobs-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            try:
                json.dump({"schema_version": VERSION, "jobs": jobs}, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, self.filename)
                sync_directory(self.filename.parent)
            finally:
                temporary.unlink(missing_ok=True)

    def job_lock(self, job_id):
        return file_lock(self.lock_dir / f"job-{job_id}", wait=False)

    def tuner_lease(self, device_id, index):
        return file_lock(self.lock_dir / f"tuner-{device_id}-{index}", wait=False)

    def log_path(self, job_id):
        return self.log_dir / f"{job_id}.log"


def run_bounded(command, seconds=3, deadline=None):
    timeout = seconds if deadline is None else min(seconds, deadline - time.time())
    if timeout <= 0:
        raise device_error("The acquisition window closed before the device could be queried.")
    try:
        reply = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            text=True, encoding="utf-8", errors="replace", check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise device_error(f"{Path(command[0]).name} timed out after {timeout:.1f} seconds.") from exc
    except OSError as exc:
        raise device_error(f"{Path(command[0]).name} could not run: {exc}") from exc
    if reply.returncode:
        text = (reply.stderr.strip() or reply.stdout.strip() or f"exit {reply.returncode}")[-400:]
        raise device_error(f"{Path(command[0]).name}: {text}")
    return reply.stdout.strip()


class HDHomeRun:
    def __init__(self, address):
        self.address = address
        self.ip = None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", address):
            raise invalid("Enter an IPv4 address or a hostname for the HDHomeRun.")

    def resolve(self, deadline):
        if self.ip:
            return self.ip
        try:
            self.ip = str(ipaddress.IPv4Address(self.address))
        except ipaddress.AddressValueError:
            records = run_bounded([dependency("getent"), "ahostsv4", self.address], deadline=deadline)
            for record in records.splitlines():
                fields = record.split()
                if fields and fields[1:2] == ["STREAM"]:
                    try:
                        self.ip = str(ipaddress.IPv4Address(fields[0]))
                        break
                    except ipaddress.AddressValueError:
                        continue
            if not self.ip:
                raise device_error(f"No IPv4 address resolved for {self.address}.")
        return self.ip

    def json_endpoint(self, name, deadline=None):
        ip = self.resolve(deadline)
        url = f"http://{ip}/{name}"
        if curl := shutil.which("curl"):
            args = [curl, "-q", "-fsS", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "4", url]
        elif wget := shutil.which("wget"):
            args = [wget, "--no-config", "--no-proxy", "--tries=1", "--timeout=3",
                    "--max-redirect=0", "-nv", "-O", "-", url]
        else:
            raise state_error("Missing HTTP client. Install curl or wget.")
        try:
            payload = run_bounded(args, seconds=4, deadline=deadline)
            return json.loads(payload)
        except ValueError as exc:
            raise device_error(f"{name} from {self.address} is not valid JSON.") from exc
        except TVError as exc:
            raise TVError(exc.status, exc.code, f"{name} on {self.address}: {exc}") from exc

    def lineup(self, deadline=None):
        payload = self.json_endpoint("lineup.json", deadline)
        if not isinstance(payload, list):
            raise device_error(f"Invalid lineup.json on {self.address}.")
        lineup = {}
        for row in payload:
            if not isinstance(row, dict):
                continue
            guide = str(row.get("GuideNumber", ""))
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", guide):
                continue
            url = row.get("URL")
            name = row.get("GuideName")
            url = url if isinstance(url, str) and url.strip() else None
            if guide not in lineup or (url and not lineup[guide]["url"]):
                name = CONTROL_TEXT.sub(" ", name).strip() if isinstance(name, str) else ""
                lineup[guide] = {"channel": guide, "name": name or guide, "url": url}
        return lineup

    def _tuner(self, ip, number, deadline):
        def get(item):
            return read_tuner_field(ip, number, item, deadline)

        try:
            status = get("status")
            fields = dict(re.findall(r"(?:^|\s)(ch|lock)=([^\s=]+)", status))
            if not fields.get("ch") or not fields.get("lock"):
                raise device_error("Unrecognised /status reply.")
            if fields["ch"] != "none" or fields["lock"] != "none":
                return {"index": number, "state": "busy", "reason": f"ch={fields['ch']}, lock={fields['lock']}"}
            lock = get("lockkey")
            if lock not in ("none", "0"):
                if not lock or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}(?::[0-9]+)?|\[[0-9a-fA-F:]+\](?::[0-9]+)?", lock):
                    raise device_error("Unrecognised /lockkey reply.")
                return {"index": number, "state": "busy", "reason": "Tuner has a control lock."}
            target = get("target")
            if target != "none":
                if not re.match(r"^(?:udp|rtp|http|https)://\S+$", target):
                    raise device_error("Unrecognised /target reply.")
                return {"index": number, "state": "busy", "reason": "Tuner has a streaming target."}
            return {"index": number, "state": "free", "reason": ""}
        except (ControlError, TVError) as exc:
            return {"index": number, "state": "unknown", "reason": str(exc)}

    def status(self, store, deadline=None):
        deadline = time.time() + 10 if deadline is None else deadline
        result = {
            "address": self.address, "ip": None, "device_id": None, "name": None,
            "model": None, "firmware": None, "total": None, "free": 0, "busy": 0,
            "unknown": None, "tuners": [], "reason": "",
        }
        try:
            payload = self.json_endpoint("discover.json", deadline)
            if not isinstance(payload, dict):
                raise device_error("Invalid discover.json reply.")
            count = payload.get("TunerCount")
            device_id = payload.get("DeviceID")
            if type(count) is not int or not 1 <= count <= 64:
                raise device_error("discover.json did not provide a valid tuner count.")
            if not isinstance(device_id, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}", device_id):
                raise device_error("discover.json did not provide a valid SiliconDust DeviceID.")
            result.update({
                "ip": self.ip, "device_id": device_id.upper(), "total": count, "unknown": count,
                "name": payload.get("FriendlyName"), "model": payload.get("ModelNumber"),
                "firmware": payload.get("FirmwareVersion"),
            })
            ip = self.ip
            with ThreadPoolExecutor(max_workers=min(8, count)) as pool:
                tuners = list(pool.map(lambda i: self._tuner(ip, i, deadline), range(count)))
            for tuner in tuners:
                if tuner["state"] == "free":
                    with store.tuner_lease(result["device_id"], tuner["index"]) as lease:
                        if lease is None:
                            tuner.update(state="busy", reason="HomeFree DVR holds the local tuner lease.")
            result["tuners"] = tuners
            for value in ("free", "busy", "unknown"):
                result[value] = sum(tuner["state"] == value for tuner in tuners)
        except TVError as exc:
            result["reason"] = str(exc)
        if not result["reason"]:
            if result["unknown"]:
                result["reason"] = "Read-only status did not confirm every tuner. See the per-tuner details."
            elif not result["free"]:
                result["reason"] = "All tuners are busy."
        return result

    @staticmethod
    def stream_target(channel, index):
        try:
            url = urlsplit(channel["url"])
            port = url.port or 80
            match = re.fullmatch(r"/(?:auto|tuner[0-9]+)(/.+)", url.path)
            if url.scheme != "http" or not url.hostname or url.username or url.password or not match:
                raise ValueError
            target = urlunsplit(("", "", f"/tuner{index}{match.group(1)}", url.query, ""))
            if CONTROL_TEXT.search(channel["url"]) or not target.isascii() or " " in target:
                raise ValueError
            return port, target
        except (ValueError, TypeError) as exc:
            raise device_error(
                f"Channel {channel['channel']} has an unsupported lineup URL. "
                "Expected the SiliconDust HTTP /auto/ or /tunerN/ stream format."
            ) from exc


def named_zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise invalid(f"Unknown timezone {name!r}. Use an IANA name and install tzdata.") from exc


def parse_time(value, zone):
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise invalid(f"Use YYYY-MM-DD HH:MM or an ISO timestamp with offset. Received {value!r}.")
    try:
        if match := re.search(r"[+-]([0-9]{2}):([0-9]{2})$", value):
            if int(match[2]) >= 60 or int(match[1]) >= 24:
                raise ValueError
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is not None:
            return instant.timestamp()
        candidates = set()
        for fold in (0, 1):
            utc = instant.replace(tzinfo=zone, fold=fold).timestamp()
            if datetime.fromtimestamp(utc, zone).replace(tzinfo=None) == instant:
                candidates.add(utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise invalid(f"Invalid calendar date or time: {value!r}.") from exc
    if not candidates:
        raise invalid(f"{value} does not exist in {zone.key} due to a timezone transition.")
    if len(candidates) > 1:
        raise invalid(f"{value} is ambiguous in {zone.key}. Add an explicit UTC offset, such as +10:00 or +11:00.")
    return candidates.pop()


def parse_duration(value):
    if value in (None, ""):
        return None
    parts = value.split(":")
    try:
        if len(parts) > 1 and len(parts) <= 3:
            if not all(re.fullmatch(r"[0-9]+", part) for part in parts[:-1]):
                raise ValueError
            if not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]+)?", parts[-1]):
                raise ValueError
            if float(parts[-1]) >= 60 or (len(parts) == 3 and int(parts[-2]) >= 60):
                raise ValueError
            seconds = sum(float(part) * 60 ** index for index, part in enumerate(reversed(parts)))
        else:
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(s|ms|us)?", value)
            if not match:
                raise ValueError
            seconds = float(match[1]) * {"s": 1, "ms": 0.001, "us": 0.000001, None: 1}[match[2]]
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
        datetime.fromtimestamp(time.time() + seconds, timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise invalid("Enter a positive duration as HH:MM:SS, MM:SS or seconds, or leave it blank.") from exc
    return seconds


def padding_minutes(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        try:
            value = int(value)
        except ValueError:
            value = None
    if type(value) is not int or value < 0:
        raise invalid("Use a nonnegative whole number of minutes for recording padding.")
    return value


def local_time(epoch, zone):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, zone).isoformat(sep=" ", timespec="seconds")


def utc_time(epoch):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def display_duration(seconds):
    if seconds is None:
        return "until Ctrl+C"
    whole = round(seconds)
    return f"{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}" if whole == seconds else f"{seconds:g} seconds"


def describe(job):
    item = {key: value for key, value in job.items() if key not in ("last_enqueue", "cleanup_pending", "file_identity")}
    zone = named_zone(job["timezone"])
    for field in ("planned_start", "planned_stop", "actual_start", "actual_stop"):
        item[f"{field}_utc"] = utc_time(job[field])
        item[f"{field}_local"] = local_time(job[field], zone)
    item.update(duration=display_duration(job["duration_seconds"]), scheduler_cleanup_pending=job["cleanup_pending"])
    return item


def output_path(raw, directory, channel, start, job_id, title=None):
    if raw is not None and not isinstance(raw, str):
        raise invalid("The output filename must be a string.")
    if not raw or not raw.strip():
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", title or channel["name"]).strip("._")[:70] or "TV"
        stamp = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d_%H%M%SZ")
        raw = f"{channel['channel']}_{name}_{stamp}_{job_id[:12]}.ts"
    if raw.rsplit("/", 1)[-1] in ("", ".", ".."):
        raise invalid("Include a filename at the end of the output path.")
    try:
        path = check_path_text(Path(raw).expanduser())
    except RuntimeError as exc:
        raise invalid(f"Cannot expand the home directory in the output path: {raw}") from exc
    if not path.is_absolute():
        path = directory / path
    if not path.name.lower().endswith(".ts"):
        path = path.with_name(path.name + ".ts")
    try:
        parent = path.parent.resolve(strict=True)
        if not parent.is_dir():
            raise NotADirectoryError(parent)
    except (OSError, ValueError) as exc:
        raise invalid(f"Output directory is unavailable: {path.parent}") from exc
    if len(os.fsencode(path.name)) > os.pathconf(parent, "PC_NAME_MAX"):
        raise invalid("The output filename is too long for its directory.")
    path = parent / path.name
    if os.path.lexists(path):
        raise invalid(f"Output already exists: {path}")
    return path


def make_job(store, config, device_id, channel, start, stop, output, kind, duration, title=None):
    job_id = uuid4().hex
    path = output_path(output, config.output_dir, channel, start, job_id, title)
    stage_name = f"{path.name[:-3]}.{job_id}.partial.ts"
    if len(os.fsencode(stage_name)) > os.pathconf(path.parent, "PC_NAME_MAX"):
        stage_name = f"homefree-dvr-{job_id}.partial.ts"
    return {
        "id": job_id, "kind": kind, "device": config.device, "device_id": device_id,
        "channel": channel["channel"], "channel_name": channel["name"], "timezone": config.timezone,
        "created_at": time.time(), "planned_start": start, "planned_stop": stop,
        "actual_start": None, "actual_stop": None, "late_start_seconds": None,
        "duration_seconds": duration, "output_path": str(path),
        "partial_path": str(path.with_name(stage_name)),
        "log_path": str(store.log_path(job_id)), "output_bytes": 0, "tuner": None,
        "status": "submitting" if kind == "scheduled" else "starting",
        "reason": "", "scheduler_id": None, "cleanup_pending": False, "last_enqueue": None,
    }


def get_channel(lineup, guide):
    if not isinstance(guide, str) or guide not in lineup:
        raise invalid(f"Channel {guide!r} is absent from the current HDHomeRun lineup.")
    channel = lineup[guide]
    if not channel["url"]:
        raise device_error(f"The HDHomeRun did not provide a stream URL for channel {guide}.")
    HDHomeRun.stream_target(channel, 0)
    return channel


def require_free(probe):
    if not probe["total"]:
        raise TVError(3, "tuner_status_unknown", f"No tuner count or free tuner can be verified. {probe['reason']}", device=probe)
    if not probe["free"]:
        reason = probe["reason"]
        if probe["unknown"]:
            reason = f"{reason} {probe['unknown']} tuners have unknown status."
            raise TVError(3, "tuner_status_unknown", f"No tuner is confirmed free. {reason}", device=probe)
        raise TVError(4, "no_free_tuner", f"No tuner is confirmed free. {reason}", device=probe)


def check_paths(existing, proposed):
    claimed = {job["output_path"]: job["id"] for job in existing if job["status"] in RESERVED | {"finalizing"}}
    for job in proposed:
        path = job["output_path"]
        if path in claimed:
            raise invalid(f"Output path is already reserved by job {claimed[path]}: {path}")
        if os.path.lexists(path):
            raise invalid(f"Output already exists: {path}")
        claimed[path] = job["id"]


def check_overlap(existing, proposed, limit):
    if not proposed:
        return
    new_ids = {job["id"] for job in proposed}
    device_id = proposed[0]["device_id"]
    jobs = [job for job in existing if job["device_id"] == device_id and job["status"] in RESERVED]
    by_id = {job["id"]: job for job in [*jobs, *proposed]}
    edges = {}
    for job in by_id.values():
        edges.setdefault(job["planned_start"], ([], []))[1].append(job["id"])
        if job["planned_stop"] is not None:
            edges.setdefault(job["planned_stop"], ([], []))[0].append(job["id"])
    active = set()
    times = sorted(edges)
    for index, edge in enumerate(times):
        stops, starts = edges[edge]
        active.difference_update(stops)
        active.update(starts)
        if len(active) <= limit or not (new_ids & active):
            continue
        next_edge = times[index + 1] if index + 1 < len(times) else None
        zone = named_zone(proposed[0]["timezone"])
        window = f"{local_time(edge, zone)} to {local_time(next_edge, zone) or 'open-ended'} ({zone.key})"
        conflicts = []
        for job_id in sorted(active):
            job = by_id[job_id]
            label = f"new job {job['entry']}" if job_id in new_ids and "entry" in job else job_id
            conflicts.append({
                "id": job_id, "label": label, "channel": job["channel"],
                "start_utc": utc_time(job["planned_start"]), "stop_utc": utc_time(job["planned_stop"]),
                "start_local": local_time(job["planned_start"], zone), "stop_local": local_time(job["planned_stop"], zone),
            })
        labels = ", ".join(job["label"] + f" (ch {job['channel']})" for job in conflicts)
        suggestion = None
        if len(proposed) == 1 and proposed[0]["kind"] == "immediate":
            suggestion = max(0, math.floor(edge - proposed[0]["planned_start"]))
        raise TVError(4, "schedule_conflict",
                      f"Tuner capacity {limit} would be exceeded from {window}. Overlapping jobs: {labels}.",
                      capacity=limit, from_utc=utc_time(edge), to_utc=utc_time(next_edge),
                      jobs=conflicts, suggested_duration_seconds=suggestion)


def log_job(job, message):
    with Path(job["log_path"]).open("a", encoding="utf-8") as handle:
        log_note(handle, message)


def save_fields(store, job, **fields):
    with store.transaction() as jobs:
        persisted = jobs[job["id"]]
        persisted.update(fields)
        store.save(jobs)
        job.update(persisted)


def same_file(stage, target):
    try:
        first, second = stage.lstat(), target.lstat()
        return stat.S_ISREG(first.st_mode) and stat.S_ISREG(second.st_mode) and (
            first.st_dev, first.st_ino
        ) == (second.st_dev, second.st_ino)
    except FileNotFoundError:
        return False


def recording_identity(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def stage_fields(stage):
    try:
        file = stage.lstat()
    except FileNotFoundError:
        return {"output_bytes": 0}
    if stat.S_ISREG(file.st_mode) and file.st_size:
        return {"output_bytes": file.st_size, "file_identity": recording_identity(file)}
    return {"output_bytes": 0}


def publish(store, jobs, job):
    stage, target = Path(job["partial_path"]), Path(job["output_path"])
    try:
        if not same_file(stage, target):
            os.link(stage, target, follow_symlinks=False)
        sync_directory(target.parent)
    except OSError as exc:
        job.update(status="partial" if stage_fields(stage)["output_bytes"] else "failed", reason=f"Output publication failed: {exc}")
    else:
        job.update(status="completed", reason="")
    store.save(jobs)
    if job["status"] == "completed":
        stage.unlink(missing_ok=True)


def finish(store, job, status, reason="", stop=None):
    stage = Path(job["partial_path"])
    if reason:
        log_job(job, reason)
    file_fields = stage_fields(stage)
    size = file_fields["output_bytes"]
    with store.transaction() as jobs:
        persisted = jobs[job["id"]]
        if persisted.get("cancel_requested"):
            status, reason = ("partial" if size else "cancelled"), CANCELLED_REASON
            log_job(job, reason)
        if status == "completed" and size:
            persisted.update(status="finalizing", reason="", actual_stop=stop, **file_fields)
            store.save(jobs)
            publish(store, jobs, persisted)
            if persisted["reason"]:
                log_job(persisted, persisted["reason"])
        else:
            if size:
                status = "partial"
            else:
                stage.unlink(missing_ok=True)
                if status == "completed":
                    status, reason = "failed", "No MPEG-TS data was captured."
                elif status == "partial":
                    status = "failed"
            persisted.update(status=status, reason=reason, actual_stop=stop, **file_fields)
            store.save(jobs)
        job.update(persisted)
    return job


def repair_local(store, jobs):
    """Recover an interrupted publication and expire or release stale reservations."""
    now = time.time()
    changed = False
    for job in jobs.values():
        if job["status"] in PENDING and job["planned_stop"] <= now:
            job.update(status="missed", reason="The recording window expired before a worker could claim it.",
                       cleanup_pending=True)
            log_job(job, job["reason"])
            changed = True
        if job["status"] not in CAPTURING | {"completed"}:
            continue
        stage, target = Path(job["partial_path"]), Path(job["output_path"])
        if job["status"] == "completed" and not stage.exists():
            continue
        with store.job_lock(job["id"]) as lease:
            if lease is None:
                continue
            if job["status"] == "completed":
                if same_file(stage, target):
                    stage.unlink(missing_ok=True)
            elif job["status"] == "finalizing":
                publish(store, jobs, job)
                if job["reason"]:
                    log_job(job, job["reason"])
            else:
                file_fields = stage_fields(stage)
                size = file_fields["output_bytes"]
                if not size and stage.exists():
                    stage.unlink()
                cancelled = job.get("cancel_requested", False)
                reason = CANCELLED_REASON if cancelled else "The recording worker was interrupted. Its exact stop time is unknown."
                status = "partial" if size else "cancelled" if cancelled else "failed"
                job.update(status=status, reason=reason, **file_fields)
                log_job(job, job["reason"])
                changed = True
    if changed:
        store.save(jobs)


def queue_one(store, jobs, scheduler, job, new_submission):
    warning = ""
    try:
        receipt, warning = scheduler.enqueue(
            job["id"], job["planned_start"], CORE, store.filename.parent, Path(job["log_path"]),
        )
    except SchedulerError as exc:
        try:
            matches = scheduler.registrations([job["id"]])[job["id"]]
        except SchedulerError as inspection:
            job.update(status="submitting", scheduler_id=None,
                       reason=f"{exc} Could not verify the registration: {inspection}")
        else:
            if matches:
                job.update(status="queued", scheduler_id=matches[0], reason="", last_enqueue=time.time())
                warning = f"Recovered scheduler registration {matches[0]} after an incomplete acknowledgement."
            else:
                status = "failed" if new_submission and not exc.receipt_uncertain else "submitting"
                job.update(status=status, scheduler_id=None, reason=str(exc))
    else:
        job.update(status="queued", reason=warning, scheduler_id=receipt, last_enqueue=time.time())
    store.save(jobs)
    if job["reason"] or warning:
        log_job(job, job["reason"] or warning)
    return warning


def complete_queue_cleanup(jobs, job):
    job["cleanup_pending"] = False
    if job.get("delete_after_cleanup"):
        del jobs[job["id"]]


def recover_queue(store, jobs, scheduler):
    eligible = [job for job in jobs.values() if job["status"] in PENDING or job["cleanup_pending"]]
    if not eligible:
        return []
    try:
        registrations = scheduler.registrations([job["id"] for job in eligible])
    except SchedulerError as exc:
        return [f"Scheduler reconciliation deferred. {exc}"]
    warnings = []
    daemon_ready = None
    for job in eligible:
        if job["status"] in PENDING and job["planned_stop"] <= time.time():
            job.update(status="missed", reason="The recording window expired before a worker could claim it.",
                       cleanup_pending=True)
            store.save(jobs)
            log_job(job, job["reason"])
        handles = registrations[job["id"]]
        try:
            if job["cleanup_pending"]:
                for at_id in handles:
                    scheduler.remove(at_id)
                complete_queue_cleanup(jobs, job)
                store.save(jobs)
            elif handles:
                keep = job["scheduler_id"] if job["scheduler_id"] in handles else handles[0]
                if job["status"] != "queued" or keep != job["scheduler_id"]:
                    job.update(status="queued", scheduler_id=keep, reason="", last_enqueue=time.time())
                    store.save(jobs)
                for at_id in handles:
                    if at_id != keep:
                        scheduler.remove(at_id)
            elif job["last_enqueue"] and job["planned_start"] <= time.time() < job["last_enqueue"] + 3:
                # A scheduler can hand a due job to the worker between atq and at -c.
                continue
            else:
                with store.job_lock(job["id"]) as lock:
                    if lock is None:
                        continue
                if job["status"] == "queued":
                    job.update(status="submitting", scheduler_id=None,
                               reason="The previous scheduler registration is missing. Recovery is pending.")
                    store.save(jobs)
                if daemon_ready is None:
                    try:
                        scheduler.verify_available()
                        daemon_ready = True
                    except SchedulerError as exc:
                        daemon_ready = False
                        warnings.append(f"Scheduler reconciliation deferred. {exc}")
                if daemon_ready:
                    warning = queue_one(store, jobs, scheduler, job, new_submission=False)
                    if warning or job["reason"]:
                        warnings.append(f"{job['id']}: {warning or job['reason']}")
        except SchedulerError as exc:
            warnings.append(f"{job['id']}: {exc}")
    return warnings


def app_env(setting):
    return os.environ.get(f"HOMEFREE_DVR_{setting}") or None


def read_launch_defaults():
    launcher = CORE.with_name("HomeFree-DVR.sh")
    try:
        output = subprocess.check_output(
            ["bash", str(launcher), "--print-defaults"], stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=5,
        )
        return dict(record.split("=", 1) for record in os.fsdecode(output).split("\0") if record)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise state_error(f"Cannot read defaults from {launcher.name}: {exc}") from exc


def config_for(args):
    defaults = read_launch_defaults()
    args.device = getattr(args, "device", app_env("DEVICE")
                          or os.environ.get(f"{PREVIOUS_APP_ID.upper()}_DEVICE") or defaults["DEVICE"])
    args.timezone = getattr(args, "timezone", app_env("TZ")
                            or os.environ.get(f"{PREVIOUS_APP_ID.upper()}_TZ") or defaults["TZ"])
    output_env = app_env("OUTPUT_DIR")
    base = getattr(args, "output_dir", output_env or defaults["JOB_LOG_BASE"])
    default_output_dir = defaults["OUTPUT_DIR"]
    args.output_dir = Path(getattr(args, "output_dir", output_env or default_output_dir)).expanduser()
    if args.command == "_worker":
        # Earlier scheduler entries pass the shared base as --output-dir.
        job_dir, log_dir = args.job_dir, args.log_dir
    else:
        base = output_env or base
        job_dir = app_env("JOB_DIR")
        log_dir = app_env("LOG_DIR")
    base = Path(base).expanduser()
    args.job_dir = Path(job_dir or base / "jobs").expanduser()
    args.log_dir = Path(log_dir or base / "logs").expanduser()
    args.state_dir = getattr(args, "state_dir", app_env("STATE_DIR") or DEFAULT_STATE_DIR)
    return args


def read_specs(args):
    if args.jobs_file is None:
        if args.channel is None or args.start is None or args.stop is None:
            raise invalid("Schedule requires --channel, --start and --stop, or --jobs-file.")
        return [{"channel": args.channel, "start": args.start, "stop": args.stop, "output": args.output}]
    if any(value is not None for value in (args.channel, args.start, args.stop, args.output)):
        raise invalid("Use --jobs-file on its own or supply a single job with --channel, --start and --stop.")
    try:
        if args.jobs_file == "-":
            specs = json.load(sys.stdin)
        else:
            with open(args.jobs_file, encoding="utf-8") as handle:
                specs = json.load(handle)
    except (ValueError, OSError) as exc:
        raise invalid(f"Cannot read the jobs list: {exc}") from exc
    if not isinstance(specs, list) or not specs or any(not isinstance(spec, dict) for spec in specs):
        raise invalid("The jobs file must contain a nonempty JSON array of job objects.")
    return specs


def submit(store, args, scheduler):
    zone = named_zone(args.timezone)
    specs = read_specs(args)
    device = HDHomeRun(args.device)
    probe = device.status(store)
    require_free(probe)
    if len(specs) > probe["free"]:
        raise TVError(4, "batch_limit", f"This session can add up to {probe['free']} jobs. Received {len(specs)}.",
                      free=probe["free"], requested=len(specs))
    if not args.preview:
        dependency("ffmpeg")
    lineup = device.lineup()
    proposals = []
    for index, spec in enumerate(specs, 1):
        try:
            channel = get_channel(lineup, spec.get("channel"))
            start, stop = parse_time(spec.get("start"), zone), parse_time(spec.get("stop"), zone)
            if stop <= start:
                raise invalid("Stop must be after start. Use the next calendar date for an overnight recording.")
            before = padding_minutes(spec.get("pre_padding_minutes", 0))
            after = padding_minutes(spec.get("post_padding_minutes", 0))
            title = spec.get("programme_title")
            if title is not None and (not isinstance(title, str) or not title.strip() or CONTROL_TEXT.search(title)):
                raise invalid("The programme title must be a nonempty line of text.")
            try:
                padded_start, padded_stop = start - before * 60, stop + after * 60
                datetime.fromtimestamp(padded_start, zone)
                datetime.fromtimestamp(padded_stop, zone)
            except (ValueError, OverflowError, OSError) as exc:
                raise invalid("Recording padding puts the start or stop outside the supported date range.") from exc
            job = make_job(store, args, probe["device_id"], channel, padded_start, padded_stop,
                           spec.get("output"), "scheduled", padded_stop - padded_start, title)
            job["entry"] = index
            if title is not None:
                job["programme_title"] = title
            if title is not None or before or after:
                job.update(requested_start=start, requested_stop=stop,
                           pre_padding_minutes=before, post_padding_minutes=after)
            proposals.append(job)
        except TVError as exc:
            raise TVError(exc.status, exc.code, f"Job {index}: {exc}", entry=index, **exc.details) from exc

    warnings = []
    scheduler_warning = False
    with store.transaction() as jobs:
        repair_local(store, jobs)
        if not args.preview:
            warnings.extend(recover_queue(store, jobs, scheduler))
        now = time.time()
        for job in proposals:
            if "programme_title" in job:
                if job["requested_stop"] <= now:
                    raise invalid(f"Job {job['entry']}: the programme has already ended.", entry=job["entry"])
                if job["planned_start"] < now:
                    job.update(planned_start=now, duration_seconds=job["planned_stop"] - now)
            elif job["planned_start"] <= now:
                raise invalid(f"Job {job['entry']}: the recording must start in the future, including padding.",
                              entry=job["entry"])
        check_paths(jobs.values(), proposals)
        check_overlap(jobs.values(), proposals, probe["total"])
        if args.preview:
            return 0, {"jobs": [describe(job) for job in proposals], "preview": True}

        for job in proposals:
            jobs[job["id"]] = job
        store.save(jobs)
        try:
            scheduler.verify_available()
        except SchedulerError as exc:
            for job in proposals:
                job.update(status="failed", reason=str(exc))
            store.save(jobs)
            for job in proposals:
                log_job(job, job["reason"])
        else:
            for job in proposals:
                if time.time() >= job["planned_stop"]:
                    job.update(status="missed", reason="The recording window expired during submission.")
                    store.save(jobs)
                    log_job(job, job["reason"])
                    continue
                warning = queue_one(store, jobs, scheduler, job, new_submission=True)
                if warning and job["reason"]:
                    warnings.append(f"{job['id']}: {warning}")
                    scheduler_warning = True
    submitted = []
    for job in proposals:
        submitted.append({**describe(job), "queued": job["status"] == "queued"})
    code = 0 if all(job["queued"] for job in submitted) and not scheduler_warning else 5
    payload = {"jobs": submitted, "warnings": warnings, "preview": False}
    if code:
        payload["error"] = {"code": "scheduler_error", "message": "One or more jobs need scheduler attention.", "details": {}}
    return code, payload


def read_gui_settings(path, state_dir):
    settings = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(settings, dict):
        raise ValueError("Expected recording settings.")
    # The GUI and terminal must use the same locks when working with the GUI's ledger.
    saved_state = CORE.parent / check_path_text(settings.get("state_dir", DEFAULT_STATE_DIR))
    return settings if saved_state.resolve() == state_dir else {}


def saved_gui_job_store(store):
    """Find the GUI's selected ledger when it uses the same runtime locks."""
    try:
        settings = read_gui_settings(GUI_SETTINGS, store.root)
        job_dir = Path(check_path_text(settings["job_dir"])).expanduser().resolve()
        log_dir = Path(check_path_text(settings["log_dir"])).expanduser().resolve()
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, TVError):
        return None
    filename = job_dir / "jobs.json"
    if filename != store.filename and filename.is_file():
        return JobStore(store.root, job_dir, log_dir)
    return None


def cancel_job(store, job_id, stop_running, scheduler, running_only=False):
    with store.transaction() as jobs:
        repair_local(store, jobs)
        job = jobs.get(job_id)
        if job is None:
            return None
        if stop_running and (job["status"] in RUNNING or job.get("cancel_requested")):
            if not job.get("cancel_requested"):
                job["cancel_requested"] = True
                store.save(jobs)
                log_job(job, "Cancellation requested by the user.")
            return {"job": describe(job), "warnings": []}
        if running_only or job["status"] not in PENDING | {"cancelled"}:
            detail = "This recording cannot be cancelled." if stop_running else "Only queued jobs can be cancelled."
            raise TVError(8, "job_not_queued", f"Job {job['id']} is {job['status']}. {detail}")
        if job["status"] != "cancelled":
            job.update(status="cancelled", reason=CANCELLED_REASON, cleanup_pending=True,
                       delete_after_cleanup=job["kind"] == "scheduled")
            # Persist the cancellation before touching at so a due worker cannot claim the job.
            store.save(jobs)
            log_job(job, job["reason"])
        warnings = []
        if job["cleanup_pending"]:
            try:
                scheduler.remove_job_registrations(job["id"])
            except SchedulerError as exc:
                warnings.append(f"Cancellation is recorded. Scheduler cleanup is pending. {exc}")
            else:
                complete_queue_cleanup(jobs, job)
                store.save(jobs)
        return {"job": describe(job), "deleted": job_id not in jobs, "warnings": warnings}


def manage(store, args, scheduler):
    if args.command == "cancel":
        result = cancel_job(store, args.job_id, args.stop_running, scheduler)
        if result is None and args.stop_running and (gui_store := saved_gui_job_store(store)):
            result = cancel_job(gui_store, args.job_id, True, scheduler, running_only=True)
        if result is None:
            raise TVError(8, "unknown_job", f"No job with ID {args.job_id!r}.")
        return 0, result
    if getattr(args, "running_only", False):
        records, warnings = [], []
        for current in (store, saved_gui_job_store(store)):
            if current is None or not current.filename.is_file():
                continue
            with current.transaction() as jobs:
                repair_local(current, jobs)
                records.extend(job for job in jobs.values() if job["status"] in CAPTURING)
    else:
        with store.transaction() as jobs:
            repair_local(store, jobs)
            warnings = recover_queue(store, jobs, scheduler)
            records = list(jobs.values())
        if getattr(args, "queued_only", False):
            records = [job for job in records if job["status"] in PENDING]
    if getattr(args, "job_id", None):
        records = [job for job in records if job["id"] == args.job_id]
        if not records:
            raise TVError(8, "unknown_job", f"No matching job with ID {args.job_id!r}.")
    records.sort(key=lambda job: (job["planned_start"], job["id"]))
    code = 5 if args.command == "recover" and warnings else 0
    return code, {"jobs": [describe(job) for job in records], "warnings": warnings}


@contextmanager
def handle_stop():
    requested = False

    def stop(_signum, _frame):
        nonlocal requested
        requested = True

    previous = {name: signal.signal(name, stop) for name in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield lambda: requested
    finally:
        for name, handler in previous.items():
            signal.signal(name, handler)


def execute_capture(store, job, source, ffmpeg, log, leases, capacity, stop_requested):
    start = source.accepted_at
    stop = job["planned_stop"]
    late = None
    if job["kind"] == "immediate":
        stop = start + job["duration_seconds"] if job["duration_seconds"] is not None else None
        source.arm(stop)
        with store.transaction() as jobs:
            repair_local(store, jobs)
            updated = {**job, "planned_start": start, "planned_stop": stop}
            check_overlap([old for old in jobs.values() if old["id"] != job["id"]], [updated], capacity)
            jobs[job["id"]].update(planned_start=start, planned_stop=stop)
            store.save(jobs)
        job.update(planned_start=start, planned_stop=stop)
    else:
        late = round(max(0, start - job["planned_start"]), 3)
        if late:
            log_note(log, f"Stream accepted {late:.3f}s after the planned start. Stop remains {utc_time(stop)}.")
    if stop is not None and time.time() >= stop:
        return finish(store, job, "missed", "The recording window closed before capture could begin.")
    if stop_requested():
        return finish(store, job, "failed", "Interrupted before capture could begin.")
    target, stage = Path(job["output_path"]), Path(job["partial_path"])
    if os.path.lexists(target):
        return finish(store, job, "failed", f"Output already exists: {target}")
    try:
        output = stage.open("xb", buffering=0)
    except OSError as exc:
        return finish(store, job, "failed", f"Cannot open staging output {stage}: {exc}")

    with output:
        save_fields(store, job, status="recording", actual_start=start, late_start_seconds=late, tuner=job["tuner"])
        log_note(log, f"Recording channel {job['channel']} on tuner {job['tuner']} to {stage}.")
        if job["kind"] == "immediate":
            print(f"Recording channel {job['channel']} to {job['output_path']}. Press Ctrl+C to stop.", file=sys.stderr)
        result = copy_stream(source, ffmpeg, output, log, Path(job["log_path"]), leases, stop, stop_requested)
        try:
            os.fsync(output.fileno())
        except OSError as exc:
            result.reason = f"Recording output could not be flushed: {exc}"
    if not result.reason and late is not None and late >= 1:
        result.reason = f"Recording started {late:.3f} seconds late and stopped at its original end."
    status = "partial" if result.reason else "completed"
    return finish(store, job, status, result.reason, result.stop)


def capture(store, job, lock, signal_requested):
    revision = None
    cancelled = False

    def stop_requested():
        nonlocal revision, cancelled
        if signal_requested() or cancelled:
            return True
        try:
            info = store.filename.stat()
        except FileNotFoundError:
            return False
        current = info.st_ino, info.st_mtime_ns
        if current != revision:
            cancelled = store.read_jobs().get(job["id"], {}).get("cancel_requested", False)
            revision = current
        return cancelled

    scheduled = job["kind"] == "scheduled"
    limit = min(job["planned_stop"], time.time() + TUNER_WAIT) if scheduled else time.time() + 15
    try:
        target = Path(job["output_path"])
        if os.path.lexists(target):
            return finish(store, job, "failed", f"Output already exists: {target}")
        if not target.parent.is_dir():
            return finish(store, job, "failed", f"Output directory is unavailable: {target.parent}")
        ffmpeg = dependency("ffmpeg")
        device = HDHomeRun(job["device"])
        channel = None
        last = "No tuner is confirmed free."
        with Path(job["log_path"]).open("a", encoding="utf-8", buffering=1) as log:
            log_note(log, f"Starting job {job['id']} for channel {job['channel']} on {job['device']}.")
            while time.time() < limit and not stop_requested():
                probe = device.status(store, limit)
                if probe["device_id"] and probe["device_id"] != job["device_id"]:
                    raise device_error(f"{job['device']} now reports a different DeviceID ({probe['device_id']}).")
                if channel is None and probe["device_id"] and time.time() < limit:
                    try:
                        lineup = device.lineup(limit)
                    except TVError as exc:
                        last = str(exc)
                        log_note(log, last)
                    else:
                        channel = get_channel(lineup, job["channel"])
                if channel is not None and probe["free"]:
                    for tuner in probe["tuners"]:
                        if stop_requested() or time.time() >= limit:
                            break
                        if tuner["state"] != "free":
                            continue
                        index = tuner["index"]
                        with store.tuner_lease(job["device_id"], index) as tuner_lock:
                            if tuner_lock is None:
                                last = f"Another HomeFree DVR worker reserved tuner {index}."
                                continue
                            port, path = device.stream_target(channel, index)
                            leases = (lock, tuner_lock)
                            try:
                                source = open_source(probe["ip"], port, path, log, leases, limit, stop_requested)
                            except StreamError as exc:
                                last = f"Tuner {index}: {exc}"
                                log_note(log, last)
                                if exc.retry:
                                    continue
                                return finish(store, job, "failed", last)
                            try:
                                job["tuner"] = index
                                if scheduled:
                                    source.arm(job["planned_stop"])
                                return execute_capture(store, job, source, ffmpeg, log, leases, probe["total"], stop_requested)
                            finally:
                                source.close()
                elif not probe["free"]:
                    last = probe["reason"] or "No tuner is confirmed free."
                    detail = "; ".join(
                        f"tuner {row['index']}: {row['reason']}" for row in probe["tuners"] if row["reason"]
                    )
                    if detail:
                        last += " " + detail
                log_note(log, last)
                if not scheduled:
                    break
                time.sleep(min(TUNER_RETRY, max(0, limit - time.time())))
            if stop_requested():
                return finish(store, job, "failed", "Interrupted before capture could begin.")
            if scheduled:
                reason = f"No tuner could be acquired within the allowed start window. {last}"
                return finish(store, job, "missed", reason)
            return finish(store, job, "failed", last)
    except TVError as exc:
        finish(store, job, "failed", str(exc))
        if not scheduled and exc.code == "schedule_conflict":
            raise
        return job
    except (OSError, StreamError) as exc:
        return finish(store, job, "failed", f"Recording I/O failed: {exc}", time.time() if job["actual_start"] else None)


def run_worker(store, job_id):
    if not JOB_ID.fullmatch(job_id):
        raise invalid("Invalid job ID.")
    with handle_stop() as stop_requested, store.job_lock(job_id) as lock:
        if lock is None:
            return 0
        while not stop_requested():
            with store.transaction() as jobs:
                job = jobs.get(job_id)
                if job is None or job["kind"] != "scheduled" or job["status"] not in PENDING:
                    return 0
                now = time.time()
                if job["planned_stop"] <= now:
                    job.update(status="missed", reason="The recording window expired before the scheduler launched the worker.",
                               cleanup_pending=True)
                    store.save(jobs)
                    log_job(job, job["reason"])
                    return 6
                if now >= job["planned_start"]:
                    job.update(status="starting", reason="")
                    store.save(jobs)
                    break
                delay = job["planned_start"] - now
            time.sleep(min(1, delay))
        else:
            return 130
        result = capture(store, job, lock, stop_requested)
        return 0 if result["status"] == "completed" else 6


def immediate(store, args):
    named_zone(args.timezone)
    duration = parse_duration(args.duration)
    device = HDHomeRun(args.device)
    if args.preview:
        channel = get_channel(device.lineup(), args.channel)
        start = time.time()
        job = make_job(store, args, None, channel, start, start + duration if duration else None,
                       args.output, "immediate", duration)
        return 0, {"job": describe(job), "preview": True}

    dependency("ffmpeg")
    probe = device.status(store)
    require_free(probe)
    channel = get_channel(device.lineup(), args.channel)
    start = time.time()
    job = make_job(store, args, probe["device_id"], channel, start, start + duration if duration else None,
                   args.output, "immediate", duration)
    with handle_stop() as stop_requested, store.job_lock(job["id"]) as lock:
        with store.transaction() as jobs:
            repair_local(store, jobs)
            # Anchor the preflight interval after obtaining the transaction lock.
            start = time.time()
            job.update(planned_start=start, planned_stop=start + duration if duration else None)
            check_paths(jobs.values(), [job])
            check_overlap(jobs.values(), [job], probe["total"])
            jobs[job["id"]] = job
            store.save(jobs)
        result = capture(store, job, lock, stop_requested)
        stopped = stop_requested() or result.get("cancel_requested")
        code = 0 if result["status"] == "completed" else 130 if stopped else 6
        payload = {"job": describe(result), "preview": False}
        if code:
            payload["error"] = {"code": "recording_error", "message": result["reason"], "details": {}}
        return code, payload


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise invalid(message)


def arguments(argv):
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--device", metavar="HOST", help="HDHomeRun address (default in HomeFree-DVR.sh)")
    common.add_argument("--timezone", metavar="ZONE",
                        help="IANA timezone (default in HomeFree-DVR.sh, GUI also supports auto)")
    common.add_argument("--output-dir", metavar="DIR", help="base directory for relative recording paths")
    common.add_argument("--state-dir", metavar="DIR", help="local runtime lock directory")
    common.add_argument("--json", action="store_true", help="emit one versioned JSON response")
    cli = ArgumentParser(prog="HomeFree-DVR.sh", parents=[common],
                         description="Record HDHomeRun broadcasts as MPEG-TS files.",
                         epilog="Run without a command for the menu. --schedule opens the scheduling prompts.")
    commands = cli.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser("status", parents=[common], help="read the device and tuner status")
    commands.add_parser("channels", parents=[common], help="read the current channel lineup")
    record = commands.add_parser("record-now", parents=[common], help="record one channel")
    record.add_argument("--channel", required=True)
    record.add_argument("--duration", help="HH:MM:SS or seconds. Blank records until Ctrl+C.")
    record.add_argument("--output", help="preferred filename or path, with .ts added if needed")
    record.add_argument("--preview", action="store_true", help="validate channel, duration and output without recording")
    schedule = commands.add_parser("schedule", parents=[common], help="queue one or more future recordings")
    schedule.add_argument("--channel")
    schedule.add_argument("--start", help="YYYY-MM-DD HH:MM or ISO timestamp with UTC offset")
    schedule.add_argument("--stop", help="YYYY-MM-DD HH:MM or ISO timestamp with UTC offset")
    schedule.add_argument("--output", help="preferred filename or path, with .ts added if needed")
    schedule.add_argument("--jobs-file", help="JSON array of jobs. Use - to read from stdin.")
    schedule.add_argument("--preview", action="store_true", help="validate the batch without queuing")
    listing = commands.add_parser("list", parents=[common], help="reconcile and list durable jobs")
    filters = listing.add_mutually_exclusive_group()
    filters.add_argument("--queued-only", action="store_true", help="show queued recordings")
    filters.add_argument("--running-only", action="store_true", help="show recordings in progress")
    listing.add_argument("--job-id")
    cancel = commands.add_parser("cancel", parents=[common], help="cancel and delete a queued job by its HomeFree DVR ID")
    cancel.add_argument("--stop-running", action="store_true", help="also allow cancelling a running recording")
    cancel.add_argument("job_id")
    commands.add_parser("recover", parents=[common], help="reconcile jobs and at registrations")
    gui = commands.add_parser("gui", parents=[common], help="open the local programme guide and recording controls")
    gui.add_argument("--no-browser", action="store_true", help="print the local address without opening a browser")
    internal = commands.add_parser("_worker", parents=[common], help=argparse.SUPPRESS)
    internal.add_argument("--job-dir")
    internal.add_argument("--log-dir")
    internal.add_argument("job_id")
    # Hide the scheduler's private command from the subcommand help listing.
    commands._choices_actions = [action for action in commands._choices_actions if action.dest != "_worker"]
    return cli.parse_args(argv)


def dispatch(args):
    if args.command == "channels":
        device = HDHomeRun(args.device)
        return 0, {"address": args.device, "channels": list(device.lineup().values())}
    store = JobStore(args.state_dir, args.job_dir, args.log_dir)
    if args.command == "status":
        probe = HDHomeRun(args.device).status(store)
        payload = {"device": probe, "timezone": named_zone(args.timezone).key}
        if probe["total"] is None or probe["unknown"]:
            payload["error"] = {"code": "tuner_status_unknown", "message": probe["reason"], "details": {}}
            return 3, payload
        return 0, payload
    if args.command in ("schedule", "record-now"):
        args.output_dir = check_path_text(args.output_dir.resolve())
        args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.command == "schedule":
        return submit(store, args, None if args.preview else AtScheduler(store.root))
    if args.command == "record-now":
        return immediate(store, args)
    return manage(store, args, AtScheduler(store.root))


def human_job(job):
    stop = job["planned_stop_local"] or "Ctrl+C"
    print(f"{job['id']}  {job['status']}  {job['channel']} {job['channel_name']}")
    print(f"  {job['planned_start_local']} to {stop} ({job['timezone']}, {job['duration']})")
    print(f"  Output: {job['output_path']}")
    if job["actual_start_utc"]:
        print(f"  Actual: {job['actual_start_local']} to {job['actual_stop_local'] or 'stop unrecorded'}")
    if job["late_start_seconds"]:
        print(f"  Started {job['late_start_seconds']:.3f}s after the planned start.")
    if job["status"] == "partial":
        print(f"  Partial output: {job['partial_path']}")
    if job["status"] in RUNNING and job.get("cancel_requested"):
        print("  Cancellation requested.")
    if job["reason"]:
        print(f"  {job['reason']}")
    if job["status"] not in ("queued", "completed") and job.get("preview") is not True:
        print(f"  Job log: {job['log_path']}")


def show_result(command, payload):
    if command == "status" and "device" in payload:
        probe = payload["device"]
        unknown = "unknown" if probe["unknown"] is None else probe["unknown"]
        print(f"{probe['name'] or 'HDHomeRun'} at {probe['address']}"
              f"  ({probe['model'] or 'model unknown'}, firmware {probe['firmware'] or 'unknown'})")
        print(f"Tuners: total {probe['total'] or 'unknown'}, free {probe['free']}, "
              f"busy {probe['busy']}, unknown {unknown}")
        for tuner in probe["tuners"]:
            print(f"  tuner{tuner['index']}: {tuner['state']}"
                  f"{' (' + tuner['reason'] + ')' if tuner['reason'] else ''}")
        if probe["reason"]:
            print(probe["reason"])
    if "channels" in payload:
        for channel in payload["channels"]:
            print(f"{channel['channel']}\t{channel['name']}")
    if "jobs" in payload:
        if not payload["jobs"]:
            print("No jobs found.")
        for job in payload["jobs"]:
            if payload.get("preview"):
                print(f"Job {job['entry']}  {job['channel']} {job['channel_name']}")
                print(f"  {job['planned_start_local']} to {job['planned_stop_local']} "
                      f"({job['timezone']}, {job['duration']})")
                print(f"  Output: {job['output_path']}")
            else:
                human_job(job)
    if "job" in payload:
        if payload.get("deleted"):
            print(f"Cancelled and deleted scheduled job {payload['job']['id']}.")
        elif payload.get("preview"):
            print(f"Output: {payload['job']['output_path']} ({payload['job']['duration']})")
        else:
            human_job(payload["job"])


def main(argv):
    command = None
    json_output = "--json" in argv
    os.umask(0o077)
    try:
        args = arguments(argv)
        command = args.command
        json_output = getattr(args, "json", False)
        if command == "_worker" and not (args.job_dir or getattr(args, "output_dir", None)):
            return 0
        config_for(args)
        if command == "gui":
            from homefree_dvr_gui import serve
            return serve(args)
        if command == "_worker":
            return run_worker(JobStore(args.state_dir, args.job_dir, args.log_dir), args.job_id)
        code, payload = dispatch(args)
    except KeyboardInterrupt:
        code = 130
        payload = {"error": {"code": "interrupted", "message": "Interrupted.", "details": {}}}
    except TVError as exc:
        code, payload = exc.status, {"error": exc.payload()}
    except (OSError, UnicodeError, KeyError, TypeError) as exc:
        code = 7
        payload = {"error": state_error(f"Local state or I/O error: {exc}").payload()}

    if code and "error" not in payload:
        payload["error"] = {"code": "scheduler_error", "message": "Scheduler reconciliation is pending.", "details": {}}
    for warning in payload.get("warnings", []):
        print(f"HomeFree DVR: {warning}", file=sys.stderr)
    if "error" in payload:
        print(f"HomeFree DVR: {payload['error']['message']}", file=sys.stderr)
    if command == "schedule" and code == 5:
        for job in payload.get("jobs", []):
            if not job["queued"] and job["reason"]:
                print(f"HomeFree DVR: Job {job['id']} {job['status']}. {job['reason']}", file=sys.stderr)
    if json_output:
        print(json.dumps({"schema_version": VERSION, "command": command, "ok": code == 0, **payload}, ensure_ascii=False))
    elif command:
        show_result(command, payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
