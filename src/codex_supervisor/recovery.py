"""Recover only an enabled, failed systemd instance whose durable intent is running."""
from contextlib import closing
import re
import sqlite3
import subprocess
import sys

from codex_supervisor.config import load_config
from codex_supervisor.service import resolve_project_root


def systemctl(*arguments):
    return subprocess.run(["systemctl", "--user", *arguments],
                          check=False, capture_output=True, text=True, timeout=8)


def main():
    unit = sys.argv[1]
    if not re.fullmatch(r"codex-supervisor@[A-Za-z0-9_.-]+\.service", unit):
        raise ValueError("invalid supervisor unit")
    enabled = systemctl("is-enabled", unit)
    failed = systemctl("is-failed", unit)
    if enabled.returncode != 0 or failed.stdout.strip() != "failed":
        return 0
    config = load_config(resolve_project_root())
    uri = (config.data_dir / "supervisor.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        if conn.execute("PRAGMA user_version").fetchone() != (1,):
            print("recovery held by incompatible database version", flush=True)
            return 0
        if conn.execute("SELECT value FROM settings WHERE key='desired_state'").fetchone() != ("running",):
            print("recovery held by durable operator intent", flush=True)
            return 0
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            print("recovery held by SQLite quick_check", flush=True)
            return 0
    reset = systemctl("reset-failed", unit)
    if reset.returncode != 0:
        print(reset.stderr, file=sys.stderr)
        return reset.returncode
    start = systemctl("start", unit)
    print(start.stdout or start.stderr or f"rechecked and started {unit}", flush=True)
    return start.returncode


if __name__ == "__main__":
    raise SystemExit(main())
