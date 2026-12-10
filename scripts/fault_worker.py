#!/usr/bin/env python3
"""Test worker for the isolated canary. It cannot use a real model account."""
import http.client
import json
import os
from pathlib import Path
import sys
import time


def emit(**data):
    print(json.dumps(data), flush=True)


def main():
    operation, name, *args = sys.argv[-1].split()
    if operation == "sleep":
        emit(type="worker_begin", pid=os.getpid(), name=name, at=time.time())
        time.sleep(float(args[0]))
    elif operation == "auth":
        emit(type="error", message="HTTP 401 Unauthorized",
             name=name, source="isolated fixture")
        return 75
    elif operation in {"http", "send"}:
        port = int(args[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET" if operation == "http" else "POST", "/" + name)
            response = conn.getresponse()
            if response.status == 429:
                emit(type="error", message="HTTP 429 Too Many Requests",
                     headers={"Retry-After": response.getheader("Retry-After")})
                return 1
            response.read()
        except http.client.RemoteDisconnected:
            emit(type="error", message="unknown_delivery")
            return 1
        finally:
            conn.close()
    elif operation == "fail-once":
        marker = Path(f"{name}.started")
        if not marker.exists():
            marker.write_text(str(os.getpid()))
            emit(type="worker_begin", name=name, pid=os.getpid(), at=time.time())
            time.sleep(60)
    else:
        raise ValueError(operation)
    emit(type="worker_end", name=name, pid=os.getpid(), at=time.time())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
