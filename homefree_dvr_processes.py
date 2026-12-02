"""Find HomeFree DVR's own processes and release any inherited tuner locks."""
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import signal
import time

from homefree_dvr import CORE
from homefree_dvr_capture import MODULE as CAPTURE


LAUNCHER = CORE.with_name("HomeFree-DVR.sh")
TUNER_LOCK = re.compile(r"tuner-[0-9A-F]{8}-[0-9]+")
JOB_LOCK = re.compile(r"job-[0-9a-f]{32}")
BASH_FLAGS = re.compile(rb"(?:-[BeiuVvx]+|--noprofile|--norc|--posix)")
PYTHON = re.compile(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*)?t?")
PYTHON_FLAGS = re.compile(rb"-[bBdEIOPRqsSuvx]+")
TERM_GRACE = 6
KILL_GRACE = 2


def start_time(proc):
    try:
        fields = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] not in (b"Z", b"X"):
            return fields[19]
    except (OSError, IndexError):
        pass
    return None


def script_path(proc):
    try:
        exe = (proc / "exe").readlink().name
        if exe == "bash":
            scripts, flags = (LAUNCHER,), BASH_FLAGS
        elif PYTHON.fullmatch(exe):
            scripts, flags = (CORE, CAPTURE), PYTHON_FLAGS
        else:
            return None
        args = iter((proc / "cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")[1:])
        for arg in args:
            if arg == b"--":
                arg = next(args, b"")
                break
            if not flags.fullmatch(arg):
                break
        else:
            return None
        if not arg or arg.startswith(b"-"):
            return None
        path = Path(os.fsdecode(arg))
        if not path.is_absolute():
            path = (proc / "cwd").readlink() / path
        path = path.resolve()
        return path if path in scripts else None
    except (OSError, RuntimeError):
        return None


def holds_recording_locks(proc, lock_dir):
    tuner_held = job_held = False
    try:
        for fd in (proc / "fd").iterdir():
            try:
                path = fd.readlink()
                if path.parent != lock_dir:
                    continue
                tuner = TUNER_LOCK.fullmatch(path.name)
                job = JOB_LOCK.fullmatch(path.name)
                if not (tuner or job):
                    continue
                info = (proc / "fdinfo" / fd.name).read_bytes()
                if any(line.startswith(b"lock:") and b"FLOCK  ADVISORY  WRITE" in line
                       for line in info.splitlines()):
                    tuner_held |= bool(tuner)
                    job_held |= bool(job)
                    if tuner_held and job_held:
                        return True
            except OSError:
                continue
    except OSError:
        pass
    return False


@dataclass(frozen=True)
class Process:
    proc: Path
    started: bytes
    controller: bool

    @property
    def pid(self):
        return int(self.proc.name)

    def alive(self):
        return start_time(self.proc) == self.started

    def send(self, signum):
        pidfd = None
        try:
            # A pidfd keeps the target fixed even if Linux recycles its PID.
            if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
                try:
                    pidfd = os.pidfd_open(self.pid)
                except OSError as exc:
                    if exc.errno not in (errno.ENOSYS, errno.EPERM):
                        raise
            if self.alive():
                if pidfd is None:
                    os.kill(self.pid, signum)
                else:
                    signal.pidfd_send_signal(pidfd, signum)
        except ProcessLookupError:
            pass
        finally:
            if pidfd is not None:
                os.close(pidfd)


def find_processes(lock_dir):
    processes = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            if proc.stat().st_uid != os.geteuid():
                continue
            started = start_time(proc)
            if started is None:
                continue
            script = script_path(proc)
            if script or holds_recording_locks(proc, lock_dir):
                processes.append(Process(proc, started, script in (CORE, LAUNCHER)))
        except FileNotFoundError:
            continue
    return processes


def wait_for_exit(processes, timeout):
    deadline = time.monotonic() + timeout
    while any(process.alive() for process in processes) and time.monotonic() < deadline:
        time.sleep(0.1)


def stop_homefree_dvr(lock_dir):
    processes = find_processes(lock_dir)
    controllers = [process for process in processes if process.controller]
    for process in controllers:
        process.send(signal.SIGTERM)
    if controllers:
        wait_for_exit(processes, TERM_GRACE)

    # Pick up orphaned capture processes and children created during shutdown.
    for _ in range(2):
        remaining = find_processes(lock_dir)
        if not remaining:
            return
        for process in remaining:
            process.send(signal.SIGKILL)
        wait_for_exit(remaining, KILL_GRACE)
    if remaining := find_processes(lock_dir):
        pids = ", ".join(str(process.pid) for process in remaining)
        raise OSError(f"HomeFree DVR processes are still shutting down (PID {pids}). Try restarting again shortly.")
