from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from threading import Thread
import shutil
from queue import Empty, SimpleQueue
import signal
import subprocess
import sys
import time
import uuid

from codex_supervisor.config import SupervisorConfig, load_config
from codex_supervisor.ipc import CommandInbox
from codex_supervisor.log_parser import classify_session_file
from codex_supervisor.models import TaskKind, TaskRecord, TaskStatus
from codex_supervisor.runner import (
    Worker, launch_task, live_group_members, process_identity, worker_returncode,
)
from codex_supervisor.scheduler import Scheduler
from codex_supervisor.session_monitor import SessionMonitor
from codex_supervisor.service import resolve_project_root
from codex_supervisor.state import StateStore


def acquire_daemon_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n".encode())
    handle.flush()
    return handle


@dataclass
class RunningTask:
    task: TaskRecord
    worker: Worker
    identity: str | None
    log: Path
    deadline: float
    renew_at: float
    termination_reason: str | None = None
    group_signaled: bool = False


class Supervisor:
    def __init__(self, config: SupervisorConfig):
        self.config = config
        self.store = StateStore(config.data_dir / "supervisor.db")
        self.inbox = CommandInbox(config.data_dir / "commands")
        self.owner = f"{os.getpid()}:{uuid.uuid4().hex}"
        self.scheduler = Scheduler(self.store, config.max_concurrency, self.owner,
                                   config.lease_seconds, config.channel_limits)
        self.monitor = SessionMonitor(config.codex_home / "sessions")
        self.monitor_at = 0.0
        self.scan_worker = None
        self.scan_results = SimpleQueue()
        self.running = {}
        self.reported_pressure = False

    def tick(self):
        self._read_commands()
        desired = self.store.desired_state()
        self._poll_workers(desired)
        self._reconcile_abandoned(desired)
        if desired != "running":
            return
        monotonic_now = time.monotonic()
        if self.config.monitor_sessions:
            self._poll_sessions()
            if monotonic_now >= self.monitor_at and (
                    self.scan_worker is None or not self.scan_worker.is_alive()):
                self.scan_worker = Thread(target=self._scan_sessions, daemon=True)
                self.scan_worker.start()
                self.monitor_at = monotonic_now + self.config.monitor_interval_seconds
        pressure = self._resource_pressure()
        if pressure != self.reported_pressure:
            self.store.record_event("resource_pressure" if pressure else "resource_recovered",
                                    reason=pressure)
            self.reported_pressure = pressure
        if pressure:
            return
        for task in self.scheduler.claim_ready_tasks():
            self._start(task)

    def _resource_pressure(self):
        if shutil.disk_usage(self.config.data_dir).free < self.config.minimum_disk_free:
            return "disk"
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    if int(line.split()[1]) * 1024 < self.config.minimum_memory_free:
                        return "memory"
                    break
        return False

    def _read_commands(self):
        for path in self.inbox.pending():
            try:
                command_id, command = self.inbox.load(path)
            except (ValueError, UnicodeError):
                self.inbox.acknowledge(path, quarantine=True)
                continue
            receipt = self.store.apply_command(command_id, command)
            self.inbox.acknowledge(path, quarantine=receipt["status"] == "conflict")

    def _scan_sessions(self):
        try:
            for finding in self.monitor.scan():
                self.scan_results.put(finding)
        except OSError as exc:
            self.scan_results.put(exc)

    def _poll_sessions(self):
        for _ in range(32):
            try:
                finding = self.scan_results.get_nowait()
            except Empty:
                return
            if isinstance(finding, OSError):
                self.store.record_event("session_scan_error", error=type(finding).__name__)
                continue
            self.store.create_task(
                kind=TaskKind.RESUME_SESSION, cwd=finding.cwd,
                payload={"session_id": finding.session_id, "prompt": f"continue after {finding.reason}",
                         "retry_safe": True},
                priority=100, session_id=finding.session_id, incident_key=finding.incident_key)

    def _log_path(self, task):
        return self.config.data_dir / "logs" / f"task-{task.id}" / f"attempt-{task.lease_epoch}.jsonl"

    @staticmethod
    def _exit_token(task):
        return f"{task.lease_owner}:{task.id}:{task.lease_epoch}"

    def _guard_receipt(self, task, log_path, pid):
        if not sys.platform.startswith("linux") or not log_path or not pid:
            return None
        path = log_path.with_suffix(".exit.json")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            receipt = json.loads(raw)
            if (not isinstance(receipt, dict) or receipt.get("schema") != "supervisor-exit-v1" or
                    receipt.get("token") != self._exit_token(task) or receipt.get("guard_pid") != pid or
                    type(receipt.get("exit_code")) is not int):
                raise ValueError("invalid guard exit receipt")
            with log_path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != receipt.get("log_sha256"):
                    raise ValueError("guard log bytes changed")
        except (ValueError, OSError):
            return ("exit_receipt_invalid", None)
        path.chmod(0o400)
        return (self._exit_reason(log_path, receipt["exit_code"]),
                (str(path), hashlib.sha256(raw).hexdigest()))

    def _start(self, task):
        log_path = self._log_path(task)
        worker = None
        try:
            worker = launch_task(config=self.config, task_kind=task.kind, cwd=task.cwd,
                                 payload=task.payload, log_path=log_path,
                                 exit_token=self._exit_token(task))
            identity = process_identity(worker.process.pid)
            if sys.platform.startswith("linux") and identity is None:
                raise RuntimeError("worker died before its durable attachment")
            if not self.store.bind_process(task, worker.process.pid, identity, log_path):
                raise RuntimeError("worker lost its claim before launch")
            now = time.monotonic()
            running = RunningTask(task, worker, identity, log_path,
                                  now + self.config.worker_timeout_seconds,
                                  now + self.config.lease_seconds / 3)
            worker.release()
            self.running[task.id] = running
        except (OSError, ValueError, RuntimeError) as exc:
            if worker is not None:
                worker.close_gate()
                if worker.process.poll() is None:
                    worker.process.kill()
                worker.process.wait()
            self._finish(task, log_path, f"launch_error:{type(exc).__name__}")

    def _poll_workers(self, desired):
        now = time.monotonic()
        for task_id, running in list(self.running.items()):
            current = self.store.get_task(task_id)
            process = running.worker.process
            returncode = worker_returncode(process)
            exit_receipt = None
            if running.termination_reason:
                if returncode is None or live_group_members(process.pid):
                    continue
                reason = running.termination_reason
            elif current.status in {TaskStatus.CANCELED, TaskStatus.PAUSED} or desired == "stopped":
                running.termination_reason = "operator_interrupted" if desired != "stopped" else "desired_stopped"
                self._kill_worker(running)
                continue
            elif returncode is not None:
                self._kill_worker(running)
                if live_group_members(process.pid):
                    continue
                completed = self._guard_receipt(running.task, running.log, process.pid)
                if completed is not None:
                    reason, exit_receipt = completed
                elif sys.platform.startswith("linux") and returncode == 0:
                    reason = "exit_receipt_missing"
                else:
                    reason = self._exit_reason(running.log, returncode)
            elif now >= running.deadline:
                running.termination_reason = "worker_timeout"
                self._kill_worker(running)
                continue
            else:
                if now >= running.renew_at:
                    self.store.renew(running.task, time.time() + self.config.lease_seconds)
                    running.renew_at = now + self.config.lease_seconds / 3
                continue
            running.worker.close_gate()
            running.worker.process.poll()
            self._finish(running.task, running.log, reason, exit_receipt=exit_receipt)
            del self.running[task_id]

    @staticmethod
    def _exit_reason(log_path, exit_code):
        finding = classify_session_file(log_path)
        if exit_code == 75:
            return ("auth_blocked", None)
        if finding:
            return (finding.reason, finding.retry_after)
        if exit_code < 0:
            return f"worker_killed:{-exit_code}"
        if exit_code != 0:
            return f"worker_killed:{exit_code - 128}" if 129 <= exit_code <= 192 else f"child_exit:{exit_code}"
        return None

    @staticmethod
    def _kill_worker(running):
        process = running.worker.process
        if running.group_signaled:
            return
        if sys.platform.startswith("linux"):
            if process.returncode is not None:
                return
            observed = worker_returncode(process)
            if observed is None and process_identity(process.pid) != running.identity:
                if worker_returncode(process) is None:
                    raise RuntimeError("worker PID lost its process identity")
            if process.returncode is not None:
                return
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.kill()
        running.group_signaled = True

    def _reconcile_abandoned(self, desired):
        for row in self.store.active_tasks():
            task = self.store.get_task(row["id"])
            if task.id in self.running:
                continue
            pid = row["pid"]
            identity = row["process_identity"]
            if pid and identity and process_identity(pid) == identity:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if process_identity(pid) == identity:
                    continue
            if pid and identity and live_group_members(pid):
                # An unseen group member may still have the original output file open.
                continue
            log_path = Path(row["log_path"]) if row["log_path"] else self._log_path(task)
            reason = "controller_lost" if task.lease_epoch else "legacy_lease"
            if task.lease_epoch and pid is None and sys.platform.startswith("linux"):
                # The worker gate cannot let a command run before bind_process commits.
                reason = "prelaunch_interrupted"
            exit_receipt = None
            if desired == "stopped" and task.lease_epoch:
                reason = "desired_stopped"
            elif task.status in {TaskStatus.CANCELED, TaskStatus.PAUSED}:
                reason = "operator_interrupted"
            elif completed := self._guard_receipt(task, log_path, pid):
                reason, exit_receipt = completed
            self._finish(task, log_path, reason, exit_receipt=exit_receipt)

    def _finish(self, task, log_path, reason, *, exit_receipt=None):
        retry_after = None
        if isinstance(reason, tuple):
            reason, retry_after = reason
        retry_deadline = self._retry_deadline(task, retry_after)
        status, delay = self._outcome(task, reason, retry_deadline)
        digest = None
        if log_path is not None and log_path.is_file():
            with log_path.open("rb") as stream:
                os.fsync(stream.fileno())
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if os.name == "posix":
                log_path.chmod(0o400)
        else:
            log_path = None
        self.store.complete(task, status, reason, retry_at=delay,
                            log_path=str(log_path) if log_path else None, log_sha=digest,
                            channel_until=retry_deadline if reason == "http_429" else None,
                            exit_receipt=exit_receipt,
                            shared_budget=(self.config.shared_failure_limit, self.config.shared_failure_seconds))

    def _retry_deadline(self, task, retry_after):
        base = min(self.config.retry_cap_seconds,
                   self.config.retry_base_seconds * 2 ** min(task.attempt_count, 30))
        digest = hashlib.sha256(f"{task.id}:{task.lease_epoch}".encode()).digest()[0]
        delay = max(retry_after or 0, min(self.config.retry_cap_seconds, base * (1 + digest / 1024)))
        return time.time() + delay

    def _outcome(self, task, reason, retry_deadline):
        if reason == "auth_blocked":
            return TaskStatus.AUTH_BLOCKED, None
        if reason in {"unknown_delivery", "exit_receipt_invalid", "exit_receipt_missing"} or (
                task.payload.get("external_delivery") and
                reason not in {"http_429", "prelaunch_interrupted"} and
                not (reason or "").startswith("launch_error:")):
            return TaskStatus.UNKNOWN_DELIVERY, None
        if task.lease_epoch == 0:
            return TaskStatus.UNKNOWN_DELIVERY, None
        if reason is None:
            if task.payload.get("claim"):
                return TaskStatus.VERIFY_QUEUED, None
            return TaskStatus.EXECUTION_COMPLETE, None
        if reason in {"desired_stopped", "operator_interrupted"}:
            return TaskStatus.PAUSED, None
        retryable = reason in {"http_429", "prelaunch_interrupted"} or (task.payload.get("retry_safe") and
            (reason in {"stream_disconnect", "worker_timeout", "controller_lost"} or
             reason.startswith("worker_killed:")))
        if not retryable:
            if reason in {"stream_disconnect", "controller_lost"}:
                return TaskStatus.UNKNOWN_DELIVERY, None
            return TaskStatus.FAILED, None
        start = task.first_attempt_at or time.time()
        policy = task.payload.get("retry_policy", {})
        max_attempts = min(self.config.max_attempts, policy.get("max_attempts", self.config.max_attempts))
        max_elapsed = min(self.config.retry_budget_seconds,
                          policy.get("max_retry_elapsed", self.config.retry_budget_seconds))
        if task.lease_epoch >= max_attempts or retry_deadline - start > max_elapsed:
            return TaskStatus.EXHAUSTED, None
        return TaskStatus.BACKING_OFF, retry_deadline

    def close(self):
        for running in self.running.values():
            self._kill_worker(running)
            running.worker.close_gate()
        deadline = time.monotonic() + 2
        desired = self.store.desired_state()
        for running in self.running.values():
            process = running.worker.process
            if process.poll() is None:
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    continue
            if live_group_members(process.pid):
                continue
            reason = "desired_stopped" if desired == "stopped" else "controller_lost"
            exit_receipt = None
            if desired != "stopped" and self.store.get_task(running.task.id).status not in {
                TaskStatus.CANCELED, TaskStatus.PAUSED
            }:
                completed = self._guard_receipt(running.task, running.log, process.pid)
                if completed is not None:
                    reason, exit_receipt = completed
            self._finish(running.task, running.log, reason, exit_receipt=exit_receipt)
        self.running.clear()


def run_single_daemon_iteration(config: SupervisorConfig) -> None:
    """Compatibility helper for foreground one-shot operation and original tests."""
    lock = acquire_daemon_lock(config.data_dir / "daemon.lock")
    if lock is None:
        raise RuntimeError("daemon already running")
    with lock:
        supervisor = Supervisor(config)
        try:
            supervisor.tick()
            if supervisor.scan_worker is not None:
                supervisor.scan_worker.join(timeout=2)
                supervisor.tick()
            while supervisor.running:
                time.sleep(min(config.scheduler_interval_seconds, 0.05))
                supervisor.tick()
        finally:
            supervisor.close()


def run_forever() -> None:
    config = load_config(resolve_project_root())
    lock = acquire_daemon_lock(config.data_dir / "daemon.lock")
    if lock is None:
        raise SystemExit("daemon already running")
    with lock:
        supervisor = Supervisor(config)
        stop = False

        def stop_signal(signum, frame):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, stop_signal)
        signal.signal(signal.SIGINT, stop_signal)
        print(f"daemon started pid={os.getpid()} max_concurrency={config.max_concurrency}", flush=True)
        try:
            while not stop:
                supervisor.tick()
                time.sleep(config.scheduler_interval_seconds)
        finally:
            supervisor.close()
