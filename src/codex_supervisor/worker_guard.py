"""Wait for the durable launch record, then confine the worker to this process group."""
import os
import select
import signal
import subprocess
import sys


def main():
    fd = int(sys.argv[1])
    try:
        if os.read(fd, 1) != b"1":
            return 125
        worker = subprocess.Popen(sys.argv[2:])
        try:
            while True:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready and not os.read(fd, 1):
                    os.killpg(os.getpgrp(), signal.SIGKILL)
                code = worker.poll()
                if code is not None:
                    return code if code >= 0 else 128 - code
        finally:
            if worker.poll() is None:
                os.killpg(os.getpgrp(), signal.SIGKILL)
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
