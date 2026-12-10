#!/usr/bin/env python3
"""C1–8, C10/12 local acceptance, with actual subprocess and loopback faults."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
from threading import Thread
import time

from codex_supervisor.ipc import CommandInbox
from codex_supervisor.models import TaskStatus
from codex_supervisor.runner import process_identity
from codex_supervisor.state import StateStore


ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
PENDING = object()


def utc():
    return datetime.now(timezone.utc).isoformat()


def wait_for(fn, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = fn()
        if value is not PENDING:
            return value
        time.sleep(0.035)
    raise AssertionError(f"timed out waiting for {fn}")


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Namespace:
    def __init__(self, root, *, max_workers=2, timeout=3.2, **config):
        self.root = root
        root.mkdir(parents=True)
        self.work = root / "work"
        self.work.mkdir()
        self.data = root / "data"
        self.store = StateStore(self.data / "supervisor.db")
        self.inbox = CommandInbox(self.data / "commands")
        adapter = str(ROOT / "scripts/fault_worker.py")
        self.env = dict(os.environ,
                        CODEX_HOME=str(root / "empty-codex"), CODEX_SUPERVISOR_PROJECT_ROOT=str(root),
                        CODEX_SUPERVISOR_CODEX_BIN=PYTHON,
                        CODEX_SUPERVISOR_FAKE_CODEX_SCRIPT=adapter, CODEX_SUPERVISOR_MONITOR_SESSIONS="0",
                        CODEX_SUPERVISOR_CHANNEL_COMMANDS=json.dumps({"auth-a": adapter, "clean-b": adapter}),
                        CODEX_SUPERVISOR_CHANNEL_LIMITS='{"auth-a":1,"clean-b":1}',
                        CODEX_SUPERVISOR_MAX_CONCURRENCY=str(max_workers),
                        CODEX_SUPERVISOR_TICK_SECONDS="0.04", CODEX_SUPERVISOR_LEASE_SECONDS="1",
                        CODEX_SUPERVISOR_RETRY_BASE_SECONDS="0.15", CODEX_SUPERVISOR_RETRY_CAP_SECONDS="1",
                        CODEX_SUPERVISOR_WORKER_TIMEOUT_SECONDS=str(timeout))
        self.env.pop("CODEX_SUPERVISOR_DATA_DIR", None)
        self.env.update({f"CODEX_SUPERVISOR_{key}": str(value) for key, value in config.items()})
        self.procs = []

    def start(self):
        pathname = self.root / f"daemon-{len(self.procs) + 1}.log"
        with pathname.open("x") as logs:
            process = subprocess.Popen([PYTHON, "-m", "codex_supervisor", "start-daemon"],
                                       cwd=self.work, env=self.env, stdout=logs, stderr=logs)
        self.procs.append(process)
        return process, pathname

    def send(self, name, **message):
        return self.inbox.write_command({"command_id": name, **message})

    def submit(self, name, prompt, **kwargs):
        self.send(name, type="submit", cwd=str(self.work), kind="exec_prompt", priority=50,
                  payload={"prompt": prompt, **kwargs})

    def rows(self, sql, params=()):
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, params)]

    def task_id(self, name):
        def receipt():
            rows = self.rows("SELECT receipt_json FROM inbox WHERE command_id=?", (name,))
            if not rows:
                return PENDING
            stored = json.loads(rows[0]["receipt_json"])
            assert stored["status"] == "accepted", stored
            return stored["task_id"]
        return wait_for(receipt)

    def status(self, task_id, status):
        def actual():
            task = self.store.get_task(task_id)
            return task if task.status is status else PENDING
        return wait_for(actual)

    def pid(self, task, epoch=1):
        def actual():
            rows = self.rows("SELECT pid,process_identity FROM attempts WHERE task_id=? AND epoch=?",
                             (task, epoch))
            return rows[0] if rows and rows[0]["pid"] else PENDING
        return wait_for(actual)

    def close(self):
        for process in self.procs:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(3)

    def evidence(self, tasks=()):
        report = {"namespace": str(self.root), "attempts": [], "files": []}
        for task_id in tasks:
            for attempt in self.rows("SELECT * FROM attempts WHERE task_id=? ORDER BY epoch", (task_id,)):
                log = attempt["log_path"]
                if log and attempt["log_sha256"]:
                    assert digest(log) == attempt["log_sha256"]
                    report["files"].append({"path": log, "sha256": attempt["log_sha256"]})
                report["attempts"].append(attempt)
            for artifact in self.rows("SELECT path,sha256 FROM artifacts WHERE task_id=? AND kind='guard_exit'",
                                      (task_id,)):
                assert digest(artifact["path"]) == artifact["sha256"]
                report["files"].append(artifact)
        for path in sorted(self.root.glob("daemon-*.log")):
            report["files"].append({"path": str(path), "sha256": digest(path)})
        return report


def complete(ns, task_id):
    return ns.status(task_id, TaskStatus.EXECUTION_COMPLETE)


def c1(ns):
    ns.start()
    for label in ("a", "b", "c"):
        ns.submit(label, f"sleep {label} 0.65")
    task_ids = [ns.task_id(label) for label in ("a", "b", "c")]
    for task in task_ids:
        complete(ns, task)
    attempts = ns.rows("SELECT * FROM attempts ORDER BY started_at")
    body = [list(map(json.loads, Path(item["log_path"]).read_text().splitlines())) for item in attempts]
    first, second, third = [tuple(event["at"] for event in events[1:]) for events in body]
    overlap = min(first[1], second[1]) - max(first[0], second[0])
    assert overlap > 0.35 and third[0] >= min(first[1], second[1])
    return task_ids, {"real_worker_overlap_seconds": overlap, "times": [first, second, third], "slots": 2}


class LocalProvider(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls.append((self.path, time.time()))
        if len([call for call in self.server.calls if call[0] == self.path]) == 1:
            self.send_response(429)
            self.send_header("Retry-After", "1")
        else:
            self.send_response(200)
        self.end_headers()

    def do_POST(self):
        self.server.calls.append((self.path, time.time()))
        self.connection.shutdown(socket.SHUT_RDWR)
        self.connection.close()

    def log_message(self, template, *args):
        pass


def c2(ns, provider):
    ns.start()
    ns.submit("rl", f"http real-429 {provider.server_port}")
    task = ns.task_id("rl")
    ns.status(task, TaskStatus.BACKING_OFF)
    time.sleep(0.25)
    assert [call[0] for call in provider.calls if call[0] == "/real-429"] == ["/real-429"]
    complete(ns, task)
    times = [at for path, at in provider.calls if path == "/real-429"]
    assert len(times) == 2 and 1 <= times[1] - times[0] < 3.5
    ns.submit("rl-no-budget", f"http exhaust-429 {provider.server_port}",
              retry_policy={"max_attempts": 1, "max_retry_elapsed": 30})
    exhausted = ns.task_id("rl-no-budget")
    ns.status(exhausted, TaskStatus.EXHAUSTED)
    ns.submit("independent-after-exhaustion", f"http exhaust-429 {provider.server_port}")
    subsequent = ns.task_id("independent-after-exhaustion")
    complete(ns, subsequent)
    held_times = [at for path, at in provider.calls if path == "/exhaust-429"]
    assert len(held_times) == 2 and held_times[1] - held_times[0] >= 1
    return [task, exhausted, subsequent], {
        "scope": "actual loopback HTTP 429 with Retry-After; no provider account",
        "request_times": times, "force_ready_calls": 0,
        "account_cooldown_after_exhausted_attempt": held_times[1] - held_times[0],
    }


def c3(ns):
    ns.start()
    ns.submit("kill", "fail-once worker-kill", retry_safe=True)
    ns.submit("time", "fail-once worker-timeout", retry_safe=True)
    tasks = [ns.task_id(label) for label in ("kill", "time")]
    marker = ns.work / "worker-kill.started"
    worker_pid = wait_for(lambda: int(marker.read_text()) if marker.exists() and marker.stat().st_size else PENDING)
    identity = process_identity(worker_pid)
    assert identity
    os.kill(worker_pid, signal.SIGKILL)
    completed = [complete(ns, task) for task in tasks]
    rows = ns.rows("SELECT task_id,reason,finished_at FROM attempts WHERE epoch=1 ORDER BY task_id")
    assert [row["reason"] for row in rows] == ["worker_killed:9", "worker_timeout"]
    success = ns.rows("SELECT task_id,finished_at FROM attempts WHERE epoch=2 ORDER BY task_id")
    assert success[0]["finished_at"] < rows[1]["finished_at"]
    ns.submit("guard-kill", "fail-once guard-loss", retry_safe=True)
    guard_task = ns.task_id("guard-kill")
    guard = ns.pid(guard_task)
    guard_marker = ns.work / "guard-loss.started"
    old_child = wait_for(lambda: int(guard_marker.read_text()) if guard_marker.exists()
                         and guard_marker.stat().st_size else PENDING)
    old_identity = process_identity(old_child)
    assert old_identity
    os.kill(guard["pid"], signal.SIGKILL)
    guard_final = complete(ns, guard_task)
    assert guard_final.lease_epoch == 2 and process_identity(old_child) != old_identity
    [dead_guard] = ns.rows("SELECT reason, outcome FROM attempts WHERE task_id=? AND epoch=1", (guard_task,))
    assert dead_guard == {"reason": "worker_killed:9", "outcome": "backing_off"}
    return tasks + [guard_task], {"killed_actual_worker_pid": worker_pid, "identity": identity,
                   "recovered_epochs": [item.lease_epoch for item in completed],
                   "other_worker_continued_during_timeout": True,
                   "external_guard_kill_pid": guard["pid"], "its_child_reaped": True}


def c4(ns):
    leader, _ = ns.start()
    ns.submit("loss", "fail-once controller-loss", retry_safe=True)
    task = ns.task_id("loss")
    old = ns.pid(task)
    marker = ns.work / "controller-loss.started"
    child = wait_for(lambda: int(marker.read_text()) if marker.exists() and marker.stat().st_size else PENDING)
    child_identity = process_identity(child)
    duplicate, duplicate_log = ns.start()
    assert duplicate.wait(4) != 0 and "daemon already running" in duplicate_log.read_text()
    old_claim = ns.store.get_task(task)
    leader.kill()
    assert leader.wait(4) == -signal.SIGKILL
    replacement, _ = ns.start()
    wait_for(lambda: True if process_identity(child) != child_identity else PENDING)
    assert replacement.pid != leader.pid
    final = complete(ns, task)
    assert not ns.store.complete(old_claim, TaskStatus.EXECUTION_COMPLETE, None)
    assert final.lease_epoch == 2 and ns.store.count_active_tasks() == 0
    effective = ns.rows("SELECT * FROM attempts WHERE outcome='execution_complete'")
    assert len(effective) == 1
    ns.submit("completed-before-controller-loss", "sleep completed-before-loss 0.6", retry_safe=True)
    finished_before_loss = ns.task_id("completed-before-controller-loss")
    active = ns.pid(finished_before_loss)
    replacement.send_signal(signal.SIGSTOP)
    pathname = ns.data / "logs" / f"task-{finished_before_loss}" / "attempt-1.exit.json"
    wait_for(lambda: True if pathname.exists() else PENDING)
    replacement.kill()
    replacement.wait(4)
    after_readback, _ = ns.start()
    final2 = complete(ns, finished_before_loss)
    assert final2.lease_epoch == 1
    assert ns.rows("SELECT reason FROM attempts WHERE task_id=?", (finished_before_loss,)) == [{"reason": None}]
    return [task, finished_before_loss], {
        "old_controller_pid": leader.pid, "old_guard_pid": old["pid"],
        "old_worker_pid": child, "replacement_pid": replacement.pid,
        "old_epoch_commit_refused": True, "effective_results": len(effective),
        "durable_worker_exit_before_controller_loss": {
            "guard_pid": active["pid"], "exit_receipt": str(pathname), "receipt_sha256": digest(pathname),
            "result_readback_controller": after_readback.pid, "effective_epoch": final2.lease_epoch,
        },
    }


def c5(ns):
    ns.submit("same", "sleep once 0.05")
    original = ns.inbox.pending()[0].read_bytes()
    command_id, body = ns.inbox.load(ns.inbox.pending()[0])
    committed = ns.store.apply_command(command_id, body)
    assert len(ns.inbox.pending()) == 1
    duplicate_cli = subprocess.run(
        [PYTHON, "-m", "codex_supervisor", "submit", "--cwd", str(ns.work), "--prompt",
         "sleep once 0.05", "--command-id", "same"], env=ns.env, cwd=ns.work,
        capture_output=True, text=True, check=True)
    assert "command_id=same" in duplicate_cli.stdout
    ns.submit("same", "sleep conflicting 0.05")
    ns.start()
    task = ns.task_id("same")
    complete(ns, task)
    wait_for(lambda: True if not ns.inbox.pending() else PENDING)
    assert len(ns.store.list_tasks()) == 1 and committed["task_id"] == task
    assert len(ns.rows("SELECT * FROM inbox_conflicts")) == 1
    q = list((ns.inbox.inbox_dir / "quarantine").iterdir())
    assert len(q) == 1 and b"conflicting" in q[0].read_bytes()
    return [task], {"identical_replay_after_commit_before_ack": True,
                    "original_sha256": hashlib.sha256(original).hexdigest(),
                    "quarantined_file": str(q[0]), "quarantine_sha256": digest(q[0])}


def c6(ns, provider):
    leader, _ = ns.start()
    ns.submit("send", f"send lost-receipt {provider.server_port}", external_delivery=True)
    task = ns.task_id("send")
    ns.status(task, TaskStatus.UNKNOWN_DELIVERY)
    leader.kill()
    leader.wait(4)
    ns.start()
    ns.send("cannot-resume", type="resume", task_id=task)
    wait_for(lambda: rows if (rows := ns.rows("SELECT * FROM inbox WHERE command_id='cannot-resume'")) else PENDING)
    assert len([item for item in provider.calls if item[0] == "/lost-receipt"]) == 1
    [outbox] = ns.rows("SELECT * FROM outbox WHERE task_id=?", (task,))
    assert outbox["status"] == "send_unknown" and outbox["receipt"] is None
    return [task], {"scope": "real request accepted then TCP closed; no actual Pro/Dot marker adapter",
                    "send_count": 1, "outbox": outbox}


def c7(ns):
    leader, _ = ns.start()
    ns.submit("cancelme", "fail-once cancel-me", retry_safe=True)
    task = ns.task_id("cancelme")
    marker = ns.work / "cancel-me.started"
    child = wait_for(lambda: int(marker.read_text()) if marker.exists() and marker.stat().st_size else PENDING)
    identity = process_identity(child)
    epoch = ns.store.get_task(task)
    ns.send("cancel", type="cancel", task_id=task)
    ns.status(task, TaskStatus.CANCELED)
    wait_for(lambda: True if process_identity(child) != identity else PENDING)
    wait_for(lambda: True if ns.store.get_task(task).lease_owner is None else PENDING)
    assert not ns.store.complete(epoch, TaskStatus.EXECUTION_COMPLETE, None)
    ns.submit("stopping", "fail-once stopping", retry_safe=True)
    interrupted = ns.task_id("stopping")
    ns.status(interrupted, TaskStatus.RUNNING)
    leader.send_signal(signal.SIGSTOP)
    assert ns.store.apply_command("durable-stop", {"type": "desired_state", "value": "stopped"})["status"] == "accepted"
    ns.submit("queued-after-stop", "sleep future 0.05")
    leader.kill()
    leader.wait(4)
    ns.start()
    queued = ns.task_id("queued-after-stop")
    escaped = ns.status(interrupted, TaskStatus.PAUSED)
    assert escaped.failure_reason == "desired_stopped" and escaped.lease_epoch == 1
    assert ns.store.desired_state() == "stopped"
    assert ns.store.get_task(queued).lease_epoch == 0
    ns.send("global-continue", type="desired_state", value="running")
    complete(ns, queued)
    assert ns.store.get_task(interrupted).status is TaskStatus.PAUSED
    return [task, queued, interrupted], {"real_canceled_worker_pid": child, "canceled_commit_refused": True,
                            "desired_stop_survived_controller_restart": True,
                            "crash_after_stop_before_child_drain": "paused at epoch 1"}


def c8(ns):
    ns.start()
    ns.submit("auth", "auth first-a", channel="auth-a")
    auth = ns.task_id("auth")
    ns.status(auth, TaskStatus.AUTH_BLOCKED)
    ns.submit("queued-a", "sleep second-a 0.05", channel="auth-a")
    ns.submit("clean-b", "sleep clean-b 0.05", channel="clean-b")
    held, clean = [ns.task_id(label) for label in ("queued-a", "clean-b")]
    complete(ns, clean)
    assert ns.store.get_task(held).lease_epoch == 0
    assert ns.store.get_task(auth).lease_epoch == 1
    return [auth, held, clean], {"scope": "isolated fixture channels, one emits authentication failure",
                                 "blocked_channel": "auth-a", "healthy_channel": "clean-b"}


def pressure_probe(ns, resource):
    ns.start()
    ns.submit("accept-under-pressure", "sleep no-launch 0.05")
    task = ns.task_id("accept-under-pressure")
    events = wait_for(lambda: rows if (rows := ns.rows("SELECT * FROM events WHERE kind='resource_pressure'"))
                      else PENDING)
    assert json.loads(events[-1]["data_json"])["reason"] == resource
    assert ns.store.get_task(task).lease_epoch == 0
    ns.send("pause-queued", type="pause", task_id=task)
    ns.status(task, TaskStatus.PAUSED)
    return task, events[-1]


def c10(ns):
    task, disk_event = pressure_probe(ns, "disk")
    mem = Namespace(ns.root / "memory", MINIMUM_MEMORY_FREE=2 ** 62)
    try:
        memory_task, mem_event = pressure_probe(mem, "memory")
    finally:
        mem.close()
    return [task], {"scope": "real free-space and MemAvailable measurement against controlled floors; C3 real timeout",
                    "disk_event": disk_event, "memory_event": mem_event,
                    "memory_namespace_evidence": mem.evidence([memory_task]),
                    "configuration": ns.env["CODEX_SUPERVISOR_MINIMUM_DISK_FREE"],
                    "disk_free_bytes": os.statvfs(ns.root).f_bavail * os.statvfs(ns.root).f_frsize,
                    "dispatcher_and_operator_command_responsive": True}


def c12(ns):
    ns.start()
    ns.send("pause", type="desired_state", value="paused")
    wait_for(lambda: True if ns.store.desired_state() == "paused" else PENDING)
    ns.submit("old", "sleep prior-queue 0.05")
    task = ns.task_id("old")
    snapshot = ns.root / "pre-candidate.sqlite"
    with closing(sqlite3.connect(ns.store.db_path)) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)
    candidate_db = ns.root / "candidate.sqlite"
    candidate_db.write_bytes(snapshot.read_bytes())
    with closing(sqlite3.connect(candidate_db)) as candidate:
        candidate.execute("PRAGMA user_version=999")
    bad_sha = digest(candidate_db)
    with (ns.root / "candidate-subprocess.log").open("x") as logs:
        isolated = ns.root / "candidate-daemon-data"
        isolated.mkdir()
        candidate_runtime = isolated / "supervisor.db"
        candidate_runtime.write_bytes(candidate_db.read_bytes())
        bad = subprocess.run([PYTHON, "-m", "codex_supervisor", "start-daemon"], cwd=ns.work,
                             env=dict(ns.env, CODEX_SUPERVISOR_DATA_DIR=str(isolated)),
                             stdout=logs, stderr=logs, timeout=5, check=False)
    candidate_log = ns.root / "candidate-subprocess.log"
    assert bad.returncode != 0 and "database schema is newer" in candidate_log.read_text()
    assert digest(candidate_runtime) == bad_sha
    assert digest(candidate_db) == bad_sha, "failed validation mutated the candidate"
    assert ns.store.get_task(task).status is TaskStatus.QUEUED
    ns.send("continue", type="desired_state", value="running")
    complete(ns, task)
    baseline_schema = subprocess.check_output(
        ["git", "show", "dc0cceb2c2c44b3eaa265f2df36fdba1511947f8:src/codex_supervisor/state.py"],
        cwd=ROOT, text=True).split('SCHEMA = """', 1)[1].split('"""', 1)[0]
    legacy_snapshot = ns.root / "v0-before-migration.sqlite"
    with closing(sqlite3.connect(legacy_snapshot)) as old:
        old.executescript(baseline_schema)
        with old:
            old.execute("INSERT INTO tasks(kind,status,cwd,payload_json,priority) "
                        "VALUES ('exec_prompt','succeeded',?,'{\"prompt\":\"legacy\"}',50)", (str(ns.work),))
    legacy_sha = digest(legacy_snapshot)
    legacy_candidate = ns.root / "v0-to-v1.sqlite"
    legacy_candidate.write_bytes(legacy_snapshot.read_bytes())
    upgraded = StateStore(legacy_candidate)
    assert upgraded.get_task(1).status is TaskStatus.EXECUTION_COMPLETE
    restored = ns.root / "restored-v0.sqlite"
    restored.write_bytes(legacy_snapshot.read_bytes())
    assert digest(restored) == legacy_sha
    with closing(sqlite3.connect(restored)) as old:
        assert old.execute("PRAGMA user_version").fetchone() == (0,)
        assert old.execute("SELECT status FROM tasks").fetchone() == ("succeeded",)
    return [task], {"scope": "incompatible-version rejection, untouched active queue and online snapshot; "
                             "actual v0 migration/restoration on copies",
                    "incompatible_candidate_file": str(candidate_db), "candidate_sha256": bad_sha,
                    "failed_entrypoint_log": str(candidate_log), "failed_entrypoint_sha256": digest(candidate_log),
                    "snapshot_file": str(snapshot), "snapshot_sha256": digest(snapshot),
                    "v0_snapshot": str(legacy_snapshot), "v0_sha256": legacy_sha}


def main():
    evidence_directory = Path(sys.argv[1]).resolve()
    evidence_directory.mkdir(parents=True, exist_ok=False)
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    result = {"started_at": utc(), "version": version, "python": sys.version,
              "cases": {}, "location": str(evidence_directory)}
    with ThreadingHTTPServer(("127.0.0.1", 0), LocalProvider) as provider:
        provider.calls = []
        thread = Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        cases = {1: c1, 2: c2, 3: c3, 4: c4, 5: c5, 6: c6, 7: c7, 8: c8, 10: c10, 12: c12}
        for number, verify in cases.items():
            options = {"MINIMUM_DISK_FREE": 2 ** 62} if number == 10 else {}
            ns = Namespace(evidence_directory / f"C{number}", **options)
            task_ids = []
            detail = {"started_at": utc()}
            try:
                task_ids, observed = verify(ns, provider) if number in {2, 6} else verify(ns)
                detail.update(status="PARTIAL" if number in {6, 8, 12} else "PASS", observed=observed)
            except Exception as exc:
                import traceback

                detail.update(status="FAIL", error=repr(exc), traceback=traceback.format_exc())
            finally:
                ns.close()
                detail.update(finished_at=utc(), evidence=ns.evidence(task_ids))
                result["cases"][f"C{number}"] = detail
                print(f"C{number} {detail['status']}", flush=True)
        provider.shutdown()
    for number in (9, 11, 13):
        result["cases"][f"C{number}"] = {"status": "NOT_RUN",
                                        "scope": "project-level verification owned by coordinator"}
    result["finished_at"] = utc()
    path = evidence_directory / "AUTONOMY_ACCEPTANCE.json"
    path.write_text(json.dumps(result, indent=2) + "\n")
    return int(any(case["status"] == "FAIL" for case in result["cases"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
