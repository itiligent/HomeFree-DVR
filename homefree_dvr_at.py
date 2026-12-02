"""Linux at adapter. The caller owns transactional job state and recovery."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time


# The original application ID is still recognised in existing queue receipts.
PREVIOUS_APP_ID = "tv" + "record"


class SchedulerError(Exception):
    def __init__(self, message, receipt_uncertain=False):
        super().__init__(message)
        self.receipt_uncertain = receipt_uncertain


class AtScheduler:
    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        store_key = hashlib.sha256(os.fsencode(state_dir)).hexdigest()[:24]
        self.marker = f"# homefree-dvr-v1:{store_key}:"
        self.compatible_markers = (self.marker, f"# {PREVIOUS_APP_ID}-v1:{store_key}:")
        self.username = pwd.getpwuid(os.getuid()).pw_name
        self.path = os.pathsep.join(
            os.path.abspath(entry) for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
        )
        self.environment = {
            "PATH": os.defpath, "LC_ALL": "C", "TZ": "UTC",
            "LOGNAME": self.username, "USER": self.username,
            "HOME": str(Path.home()),
        }

    def _run(self, name, *args, script=None):
        program = shutil.which(name)
        if not program:
            raise SchedulerError(f"Missing {name}. Install the Linux at package.")
        try:
            return subprocess.run(
                [os.path.abspath(program), *args], input=script, cwd=self.state_dir,
                env=self.environment, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise SchedulerError(f"{name} did not finish within five seconds.",
                                 receipt_uncertain=script is not None) from exc
        except OSError as exc:
            raise SchedulerError(f"{name} could not finish: {exc}") from exc

    @staticmethod
    def _output(result):
        return (result.stderr.strip() or result.stdout.strip())[-1000:]

    def _require_daemon(self):
        if not shutil.which("atd", path=f"{self.path}:/usr/sbin:/sbin"):
            raise SchedulerError("Missing atd. Install the Linux at package.")
        if shutil.which("pgrep") and self._run("pgrep", "-x", "atd").returncode == 0:
            return
        if shutil.which("systemctl"):
            if self._run("systemctl", "is-active", "--quiet", "atd.service").returncode == 0:
                return
        raise SchedulerError("atd is not running or is not visible. Check the atd service.")

    def _ids(self):
        result = self._run("atq")
        if result.returncode:
            raise SchedulerError(f"Cannot read the at queue: {self._output(result)}")
        return [
            fields[0] for line in result.stdout.splitlines()
            if (fields := line.split()) and fields[0].isdigit()
            and fields[-1] == self.username
        ]

    def verify_available(self):
        self._require_daemon()
        self._ids()

    def registrations(self, job_ids):
        """Read back exact markers, including a registration whose receipt was lost."""
        found = {job_id: [] for job_id in job_ids}
        if not found:
            return found
        for at_id in self._ids():
            result = self._run("at", "-c", at_id)
            if result.returncode:
                if at_id in self._ids():
                    raise SchedulerError(f"Cannot inspect at job {at_id}: {self._output(result)}")
                continue   # atd or atrm removed this job after atq
            for line in result.stdout.splitlines():
                marker = next((prefix for prefix in self.compatible_markers if line.startswith(prefix)), None)
                if marker is not None and (job_id := line[len(marker):]) in found:
                    found[job_id].append(at_id)
                    break
        return found

    def enqueue(self, job_id, start, worker, job_dir, log_path):
        date_spec = ["now"]
        if start > time.time():
            instant = datetime.fromtimestamp(start, timezone.utc)
            date_spec = ["-t", instant.strftime("%Y%m%d%H%M.%S")]
        args = [sys.executable, "-B", str(worker), f"--state-dir={self.state_dir}",
                "_worker", f"--job-dir={job_dir}", f"--log-dir={log_path.parent}", job_id]
        command = (
            f"{self.marker}{job_id}\n"
            f"umask 077\nexport PATH={shlex.quote(self.path)}\n"
            f"exec {shlex.join(args)} >> {shlex.quote(str(log_path))} 2>&1\n"
        )
        result = self._run("at", "-M", *date_spec, script=command)
        receipt = re.search(r"(?m)^job ([0-9]+) at\b", result.stderr + "\n" + result.stdout)
        if result.returncode or not receipt:
            detail = self._output(result) or f"exit {result.returncode}"
            raise SchedulerError(f"at did not confirm a registration: {detail}",
                                 receipt_uncertain=result.returncode <= 0 or receipt is not None)
        warning = ""
        if re.search(r"daemon not running|no atd running|can.t signal atd", result.stderr, re.I):
            warning = self._output(result)
        return receipt.group(1), warning

    def remove(self, at_id):
        result = self._run("atrm", at_id)
        if result.returncode and at_id in self._ids():
            raise SchedulerError(f"Cannot remove at job {at_id}: {self._output(result)}")

    def remove_job_registrations(self, job_id):
        for at_id in self.registrations([job_id])[job_id]:
            self.remove(at_id)
