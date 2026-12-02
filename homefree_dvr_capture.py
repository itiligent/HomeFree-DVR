"""One connection per recording, supervised independently of FFmpeg's input clock."""
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

POLL = 0.10
OPEN_LIMIT = 7.0
DRAIN_LIMIT = 1.5
IO_TIMEOUT = 8.0
STALL_LIMIT = 12.0
MODULE = Path(__file__).resolve()

HDHR_ERRORS = {
    "801": "Unknown channel", "802": "Unknown transcode profile",
    "803": "System busy", "804": "Tuner in use", "805": "All tuners in use",
    "806": "Tune failed", "807": "No video data", "808": "DVR write failure",
    "809": "Playback connection limit", "810": "DVR full", "811": "Content protection required",
}


class StreamError(Exception):
    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


@dataclass
class CaptureResult:
    stop: float
    reason: str = ""


def log_note(log, message):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", file=log, flush=True)


def terminate(process):
    if process is None or process.poll() is not None:
        return
    process.kill()
    try:
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        # A kernel-blocked process still holds the inherited leases until it exits.
        pass


def _send(fd, payload):
    os.write(fd, json.dumps(payload).encode("ascii") + b"\n")
    os.close(fd)


def _download(ip, port, path, receipt_fd, parent_pid, deadline_fd):
    """Run in a child so opening and consuming the HTTP stream can be interrupted."""
    deadline = None
    os.set_blocking(deadline_fd, False)

    def watchdog(_signum, _frame):
        nonlocal deadline
        if os.getppid() != parent_pid:
            raise SystemExit(4)
        try:
            value = os.read(deadline_fd, 64)
        except BlockingIOError:
            value = b""
        if value:
            deadline = float(value)
        if deadline is not None and time.time() >= deadline:
            raise SystemExit(0)

    signal.signal(signal.SIGALRM, watchdog)
    signal.setitimer(signal.ITIMER_REAL, POLL, POLL)
    connection = http.client.HTTPConnection(ip, port, timeout=IO_TIMEOUT)
    try:
        connection.request("GET", path, headers={"User-Agent": "HomeFree-DVR/1"})
        with connection.getresponse() as response:
            _send(receipt_fd, {
                "status": response.status,
                "hdhr_error": (response.getheader("X-HDHomeRun-Error") or "").split()[:1],
                "accepted_at": time.time(),
            })
            receipt_fd = None
            if response.status != 200:
                return 2
            while block := response.read1(65536):
                data = memoryview(block)
                while data:
                    data = data[os.write(1, data):]
            print("HDHomeRun stream ended (HTTP EOF).", file=sys.stderr)
            return 3
    except BrokenPipeError:
        return 4
    except (OSError, ValueError, http.client.HTTPException) as exc:
        if receipt_fd is not None:
            try:
                _send(receipt_fd, {"error": f"{type(exc).__name__}: {exc}"[:600]})
            except OSError:
                pass
        print(f"HDHomeRun stream error: {exc}", file=sys.stderr)
        return 4
    finally:
        connection.close()


class Source:
    def __init__(self, process, stop_fd, accepted_at):
        self.process = process
        self.stop_fd = stop_fd
        self.accepted_at = accepted_at

    def arm(self, stop):
        if stop is not None:
            os.write(self.stop_fd, str(stop).encode("ascii"))
        os.close(self.stop_fd)
        self.stop_fd = None

    def close(self):
        terminate(self.process)
        self.process.stdout.close()
        if self.stop_fd is not None:
            os.close(self.stop_fd)
            self.stop_fd = None


def open_source(ip, port, path, log, leases, wall_limit, stop_requested):
    end = time.monotonic() + OPEN_LIMIT
    receipt_reader, receipt_writer = os.pipe()
    stop_reader, stop_writer = os.pipe()
    process = None
    handed_off = False
    try:
        process = subprocess.Popen(
            [sys.executable, "-B", str(MODULE), ip, str(port), path,
             str(receipt_writer), str(os.getpid()), str(stop_reader)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
            start_new_session=True, pass_fds=(receipt_writer, stop_reader, *leases),
        )
        os.close(receipt_writer)
        receipt_writer = None
        os.close(stop_reader)
        stop_reader = None
        payload = b""
        while time.monotonic() < end and time.time() < wall_limit and not stop_requested():
            if not select.select([receipt_reader], [], [], POLL)[0]:
                continue
            block = os.read(receipt_reader, 4096)
            if not block:
                raise StreamError("The stream connection closed before the HDHomeRun replied.", True)
            payload += block
            if b"\n" not in payload:
                continue
            reply = json.loads(payload)
            if "error" in reply:
                raise StreamError(f"HDHomeRun stream connection failed: {reply['error']}", True)
            status = reply["status"]
            if status != 200:
                vendor = next(iter(reply["hdhr_error"]), "")
                name = HDHR_ERRORS.get(vendor, "Tuner or stream temporarily unavailable")
                detail = f", X-HDHomeRun-Error {vendor[:40]}" if vendor else ""
                if status == 404:
                    name = "Channel not available from the HDHomeRun"
                retry = (status in (408, 503) and vendor not in ("801", "802", "811"))
                raise StreamError(f"{name} (HTTP {status}{detail}).", retry)
            if reply["accepted_at"] >= wall_limit:
                break
            handed_off = True
            return Source(process, stop_writer, reply["accepted_at"])
        message = "Stream acquisition interrupted." if stop_requested() else "Timed out waiting for HDHomeRun stream acquisition."
        raise StreamError(message, True)
    finally:
        for fd in (receipt_reader, receipt_writer, stop_reader):
            if fd is not None:
                os.close(fd)
        if not handed_off:
            os.close(stop_writer)
            if process is not None:
                terminate(process)
                process.stdout.close()


def _log_tail(log_path, offset):
    with log_path.open("rb") as handle:
        handle.seek(max(offset, os.fstat(handle.fileno()).st_size - 65536))
        return handle.read().decode("utf-8", "replace").lower()


def _ffmpeg_error(log_path, offset, returncode):
    report = _log_tail(log_path, offset)
    disk_errors = (
        "no space left on device", "input/output error", "disk quota",
        "read-only file system", "file size limit", "error writing", "error muxing",
    )
    if any(item in report for item in disk_errors):
        return f"FFmpeg disk/output write failed (exit {returncode}). See the job log."
    return f"FFmpeg failed (exit {returncode}). See the job log."


def copy_stream(source, ffmpeg, output, log, log_path, leases, stop, stop_requested):
    """Cut off HTTP at the absolute stop and give FFmpeg only bounded drain time."""
    process = None
    log_offset = os.fstat(log.fileno()).st_size
    try:
        process = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "warning",
             "-f", "mpegts", "-probesize", "1000000", "-analyzeduration", "1500000",
             "-i", "pipe:0", "-c", "copy", "-f", "mpegts", "pipe:1"],
            stdin=source.process.stdout, stdout=output, stderr=log,
            start_new_session=True, pass_fds=tuple(leases),
        )
        source.process.stdout.close()
        last_write = time.monotonic()
        last_size = 0
        reason = ""
        interrupted = False
        while True:
            now = time.time()
            if stop_requested():
                interrupted = True
                break
            if stop is not None and now >= stop:
                if source.process.poll() not in (None, 0):
                    reason = "The HDHomeRun stream disconnected before the stop. See the job log."
                break
            if process.poll() is not None:
                report = _log_tail(log_path, log_offset)
                if process.returncode:
                    reason = _ffmpeg_error(log_path, log_offset, process.returncode)
                elif "hdhomerun stream ended" in report:
                    reason = "HDHomeRun stream ended before the recording stop (HTTP EOF)."
                elif "hdhomerun stream error" in report:
                    reason = "HDHomeRun stream failed before the recording stop. See the job log."
                else:
                    reason = "FFmpeg stopped before the recording end."
                break
            if source.process.poll() is not None:
                reason = f"HDHomeRun stream ended before the recording stop (source exit {source.process.returncode})."
                break
            size = os.fstat(output.fileno()).st_size
            if size != last_size:
                last_size = size
                last_write = time.monotonic()
            elif time.monotonic() - last_write >= STALL_LIMIT:
                reason = "No TS data written for 12 seconds. The input or output stalled."
                break
            time.sleep(min(POLL, max(0, stop - now)) if stop is not None else POLL)
        capture_stop = time.time()
        source.close()
        try:
            process.wait(timeout=DRAIN_LIMIT)
        except subprocess.TimeoutExpired:
            reason = reason or "FFmpeg did not finish within the shutdown grace."
            terminate(process)
        if process.returncode not in (None, 0):
            ffmpeg_reason = _ffmpeg_error(log_path, log_offset, process.returncode)
            if not reason or "disk/output" in ffmpeg_reason:
                reason = ffmpeg_reason
        if not reason and stop is not None and interrupted:
            reason = "Recording stopped by the user before its planned end."
        if not reason and os.fstat(output.fileno()).st_size == 0:
            reason = "FFmpeg wrote no MPEG-TS data."
        return CaptureResult(capture_stop, reason)
    finally:
        source.close()
        terminate(process)


if __name__ == "__main__":
    raise SystemExit(_download(sys.argv[1], int(sys.argv[2]), sys.argv[3],
                               int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6])))
