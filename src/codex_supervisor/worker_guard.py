"""Wait for the durable launch record, then confine the worker to this process group."""
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys


def finish(log_path, token, code):
    with log_path.open("rb") as raw:
        os.fsync(raw.fileno())
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
    receipt = log_path.with_suffix(".exit.json")
    pending = log_path.with_suffix(".exit.tmp")
    with pending.open("x", encoding="utf-8") as output:
        json.dump({"schema": "supervisor-exit-v1", "token": token, "guard_pid": os.getpid(),
                   "exit_code": code, "log_sha256": digest}, output, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    pending.replace(receipt)
    directory = os.open(log_path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return code if code >= 0 else 128 - code


def main():
    fd = int(sys.argv[1])
    log_path, token = Path(sys.argv[2]), sys.argv[3]
    try:
        if os.read(fd, 1) != b"1":
            return 125
        worker = subprocess.Popen(sys.argv[4:])
        try:
            while True:
                code = worker.poll()
                if code is not None:
                    return finish(log_path, token, code)
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready and not os.read(fd, 1):
                    code = worker.poll()
                    if code is not None:
                        return finish(log_path, token, code)
                    os.killpg(os.getpgrp(), signal.SIGKILL)
        finally:
            if worker.poll() is None:
                os.killpg(os.getpgrp(), signal.SIGKILL)
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
