#!/usr/bin/env python3
"""Test doubles for HTTP discovery, FFmpeg faults and the Linux at queue."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sys
import time
from urllib.request import urlopen


ROOT = Path(sys.argv[0]).parent.parent
TOOL = Path(sys.argv[0]).name
ARGS = sys.argv[1:]
CONFIG = json.loads((ROOT / "mock.json").read_text(encoding="utf-8"))


@contextmanager
def queue():
    with (ROOT / "mock-at.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = ROOT / "mock-at.json"
        state = json.loads(path.read_text()) if path.exists() else {"next": 1, "jobs": {}}
        yield state
        path.write_text(json.dumps(state))


def main():
    if TOOL in ("pgrep", "systemctl", "atd"):
        return int(not CONFIG.get("daemon", True))
    if TOOL in ("curl", "wget"):
        try:
            with urlopen(f"http://127.0.0.1:{CONFIG['port']}/{ARGS[-1].rsplit('/', 1)[-1]}", timeout=2) as response:
                sys.stdout.buffer.write(response.read())
            return 0
        except OSError as exc:
            print(f"mock HTTP: {exc}", file=sys.stderr)
            return 1
    if TOOL == "ffmpeg":
        mode = CONFIG.get("encoder")
        if mode in ("disk-full", "stall", "stall-after-write"):
            if mode != "stall":
                block = sys.stdin.buffer.read(188 * 10)
                sys.stdout.buffer.write(block)
                sys.stdout.buffer.flush()
            if mode == "disk-full":
                print("Error writing output: No space left on device", file=sys.stderr)
                return 1
            time.sleep(60)
            return 0
        real = CONFIG["ffmpeg"]
        os.execv(real, [real, *ARGS])
    if TOOL == "atq":
        if CONFIG.get("hide_atq"):
            print("mock atq unavailable", file=sys.stderr)
            return 1
        with queue() as state:
            for job in state["jobs"]:
                print(f"{job}\tTue Dec  1 00:00:00 2026 a {os.environ['LOGNAME']}")
        return 0
    if TOOL == "atrm":
        if CONFIG.get("fail_remove"):
            print("mock atrm failed", file=sys.stderr)
            return 1
        with queue() as state:
            return int(state["jobs"].pop(ARGS[0], None) is None)
    if TOOL == "at":
        with queue() as state:
            if ARGS[0] == "-c":
                item = state["jobs"].get(ARGS[1])
                if item is None:
                    return 1
                print(item["script"], end="")
                return 0
            assert ARGS[0] == "-M" and os.environ["TZ"] == "UTC", (ARGS, os.environ["TZ"])
            assert ARGS[1] in ("-t", "now"), ARGS
            number = str(state["next"])
            state["next"] += 1
            if CONFIG.get("fail_submission") == int(number):
                print("mock at refused registration", file=sys.stderr)
                return 1
            state["jobs"][number] = {"args": ARGS, "script": sys.stdin.read(), "timezone": os.environ["TZ"]}
        if CONFIG.get("slow_receipt") == int(number):
            time.sleep(2)
        if CONFIG.get("lost_receipt") != int(number):
            print(f"job {number} at Tue Dec 1 00:00:00 2026", file=sys.stderr)
        return 0
    raise AssertionError((TOOL, ARGS))


if __name__ == "__main__":
    raise SystemExit(main())
