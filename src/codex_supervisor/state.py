from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from codex_supervisor.models import TaskKind, TaskRecord, TaskStatus


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    cwd TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    priority INTEGER NOT NULL,
    lease_owner TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS attempts (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    epoch INTEGER NOT NULL,
    owner TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    outcome TEXT,
    reason TEXT,
    pid INTEGER,
    process_identity TEXT,
    log_path TEXT,
    log_sha256 TEXT,
    PRIMARY KEY(task_id, epoch)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id),
    epoch INTEGER,
    kind TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    command_id TEXT PRIMARY KEY,
    body_sha256 TEXT NOT NULL,
    body_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_conflicts (
    command_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    body_json TEXT NOT NULL,
    PRIMARY KEY(command_id, body_sha256)
);
CREATE TABLE IF NOT EXISTS channel_holds (
    channel TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    until_at REAL,
    task_id INTEGER NOT NULL REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS provider_faults (
    channel TEXT NOT NULL,
    reason TEXT NOT NULL,
    first_at REAL NOT NULL,
    last_at REAL NOT NULL,
    failure_count INTEGER NOT NULL,
    deadline REAL NOT NULL,
    count_limit INTEGER NOT NULL,
    PRIMARY KEY(channel,reason)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    task_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY(task_id, epoch, kind),
    FOREIGN KEY(task_id, epoch) REFERENCES attempts(task_id, epoch)
);
CREATE TABLE IF NOT EXISTS reviews (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    epoch INTEGER NOT NULL,
    role TEXT NOT NULL,
    claim_sha256 TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    receipt_path TEXT NOT NULL,
    receipt_sha256 TEXT NOT NULL,
    verdict TEXT NOT NULL,
    PRIMARY KEY(task_id, epoch, role)
);
CREATE TABLE IF NOT EXISTS outbox (
    message_id TEXT PRIMARY KEY,
    task_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    channel TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    receipt TEXT,
    FOREIGN KEY(task_id, epoch) REFERENCES attempts(task_id, epoch)
);
"""

TASK_COLUMNS = {
    "lease_epoch": "INTEGER NOT NULL DEFAULT 0",
    "lease_expires_at": "REAL",
    "first_attempt_at": "REAL",
    "failure_reason": "TEXT",
    "channel": "TEXT NOT NULL DEFAULT 'codex'",
    "incident_key": "TEXT",
    "claim_key": "TEXT",
}
ACTIVE = ("launching", "running")
RELEASABLE = {"queued", "backing_off", "paused", "launching", "running"}
RETRYABLE_OPERATOR = {"paused", "auth_blocked"}
DEPENDENCY_FAILURES = {"canceled", "failed", "exhausted", "unknown_delivery",
                       "dependency_blocked", "execution_complete"}


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path, timeout=10)) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise RuntimeError("database schema is newer than this supervisor")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        with self._transaction(write=True) as conn:
            pre_migration = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            for name, declaration in TASK_COLUMNS.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {declaration}")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS incident_key_unique "
                         "ON tasks(incident_key) WHERE incident_key IS NOT NULL")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS claim_key_unique "
                         "ON tasks(claim_key) WHERE claim_key IS NOT NULL")
            conn.execute("INSERT OR IGNORE INTO settings VALUES ('desired_state', 'running')")
            if pre_migration == 0:
                count = conn.execute("UPDATE tasks SET status='execution_complete' "
                                     "WHERE status='succeeded'").rowcount
                self._event(conn, "schema_migrated", previous=0, current=1,
                            legacy_execution_only=count)
            conn.execute("PRAGMA user_version=1")

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self.db_path, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _event(conn, kind, task_id=None, epoch=None, **data):
        conn.execute("INSERT INTO events(task_id, epoch, kind, data_json, created_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (task_id, epoch, kind, json.dumps(data, sort_keys=True), time.time()))

    def _create_task(self, conn, *, kind, cwd, payload, priority, session_id=None,
                     incident_key=None):
        if not isinstance(payload, dict) or not isinstance(payload.get("prompt"), str):
            raise ValueError("payload.prompt must be text")
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("cwd must be a nonempty string")
        if kind is TaskKind.RESUME_SESSION and not isinstance(payload.get("session_id"), str):
            raise ValueError("resume task requires a session_id")
        channel = payload.get("channel", "codex")
        if not isinstance(channel, str) or not channel or len(channel) > 100:
            raise ValueError("invalid worker channel")
        dependencies = payload.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ValueError("dependencies must be a list of task IDs")
        for dep in dependencies:
            if type(dep) is not int or not conn.execute("SELECT 1 FROM tasks WHERE id=?", (dep,)).fetchone():
                raise ValueError("dependencies must identify existing tasks")
        if type(payload.get("slots", 1)) is not int or payload.get("slots", 1) < 1:
            raise ValueError("slots must be a positive integer")
        if "retry_safe" in payload and type(payload["retry_safe"]) is not bool:
            raise ValueError("retry_safe must be a boolean")
        if "external_delivery" in payload and type(payload["external_delivery"]) is not bool:
            raise ValueError("external_delivery must be a boolean")
        retry = payload.get("retry_policy")
        if retry is not None and (not isinstance(retry, dict) or
                type(retry.get("max_attempts")) is not int or retry["max_attempts"] < 1 or
                type(retry.get("max_retry_elapsed")) not in {int, float} or
                not 0 < retry["max_retry_elapsed"] <= 30 * 86400):
            raise ValueError("invalid retry_policy")
        claim = payload.get("claim")
        if claim is not None:
            self._validate_claim(claim)
            if "claim_key" in payload and payload["claim_key"] != claim["claim_id"]:
                raise ValueError("claim key disagrees with frozen claim ID")
        claim_key = claim["claim_id"] if claim else payload.get("claim_key")
        if claim_key is not None and (not isinstance(claim_key, str) or not claim_key):
            raise ValueError("invalid claim key")
        if payload.get("external_delivery"):
            marker = payload.get("external_marker")
            if marker is not None and (not isinstance(marker, str) or not marker.strip() or len(marker) > 512):
                raise ValueError("invalid external marker")
            # A new command/task ID is not proof the previous send failed. Include outstanding
            # and still queued sends so concurrent submissions cannot both arm the same payload.
            prior = conn.execute(
                "SELECT t.id,t.payload_json,t.session_id FROM tasks t WHERE t.channel=? "
                "AND json_extract(t.payload_json,'$.external_delivery')=1 AND "
                "(json_extract(t.payload_json,'$.external_marker')=? OR "
                "json_extract(t.payload_json,'$.prompt')=?) ORDER BY t.id", (channel, marker, payload["prompt"]))
            for row in prior:
                old_payload = json.loads(row["payload_json"])
                # Unknown adapter fields may carry attachment hashes, transformations or account
                # targets. Only controls that are known not to enter the outbound message can differ.
                controls = {"external_marker", "retry_policy", "retry_safe", "slots", "dependencies"}
                same_body = (row["session_id"] == session_id and
                             {k: v for k, v in old_payload.items() if k not in controls} ==
                             {k: v for k, v in payload.items() if k not in controls})
                if marker is not None and marker == old_payload.get("external_marker"):
                    if not same_body:
                        raise ValueError("external marker has different frozen content")
                    return row["id"]
                if same_body and marker is None and old_payload.get("external_marker") is None:
                    return row["id"]
                if same_body and conn.execute(
                        "SELECT 1 FROM outbox WHERE task_id=? AND status IN ('armed','send_unknown')",
                        (row["id"],)).fetchone():
                    raise ValueError("original external send still awaiting reconciliation")
        cursor = conn.execute(
            "INSERT OR IGNORE INTO tasks(kind,status,cwd,payload_json,priority,session_id,"
            "channel,incident_key,claim_key) VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?)",
            (kind.value, cwd, json.dumps(payload, sort_keys=True), priority,
             session_id, channel, incident_key, claim_key))
        if cursor.rowcount:
            task_id = cursor.lastrowid
            self._event(conn, "task_created", task_id, channel=channel)
            return task_id
        if claim_key is not None:
            old = conn.execute("SELECT * FROM tasks WHERE claim_key=?", (claim_key,)).fetchone()
            if old:
                if (old["kind"], old["cwd"], old["priority"], json.loads(old["payload_json"])) != (
                        kind.value, cwd, priority, payload):
                    raise ValueError("claim key already has a different specification")
                return old["id"]
        old = conn.execute("SELECT id FROM tasks WHERE incident_key=?", (incident_key,)).fetchone()
        if old:
            return old["id"]
        raise ValueError("task was not inserted")

    @staticmethod
    def _validate_claim(claim):
        if not isinstance(claim, dict) or set(claim) != {
            "claim_id", "input_manifest_hash", "base_commit", "role", "deadline",
        }:
            raise ValueError("claim needs frozen identity, input hash, base commit, role and deadline")
        for name in ("claim_id", "input_manifest_hash"):
            if not isinstance(claim[name], str) or not re.fullmatch(r"[0-9a-f]{64}", claim[name]):
                raise ValueError(f"invalid {name}")
        if not isinstance(claim["base_commit"], str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", claim["base_commit"]):
            raise ValueError("invalid base commit")
        if not isinstance(claim["role"], str) or not claim["role"].strip():
            raise ValueError("missing claim role")
        if type(claim["deadline"]) not in {int, float} or not 0 < claim["deadline"] < (2 ** 53):
            raise ValueError("invalid claim deadline")

    def record_event(self, kind, **data):
        with self._transaction(write=True) as conn:
            self._event(conn, kind, **data)

    def create_task(self, **kwargs) -> int:
        with self._transaction(write=True) as conn:
            return self._create_task(conn, **kwargs)

    def get_task(self, task_id: int) -> TaskRecord:
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return self._row_to_task(row)

    def list_tasks(self, *, limit: int = 50) -> list[TaskRecord]:
        with self._transaction() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [self._row_to_task(row) for row in rows]

    def active_tasks(self):
        with self._transaction() as conn:
            return conn.execute(
                "SELECT tasks.*, attempts.pid, attempts.process_identity, attempts.log_path "
                "FROM tasks LEFT JOIN attempts ON tasks.id=attempts.task_id "
                "AND tasks.lease_epoch=attempts.epoch WHERE tasks.status IN (?,?) "
                "OR tasks.lease_owner IS NOT NULL", ACTIVE
            ).fetchall()

    def count_active_tasks(self) -> int:
        return len(self.active_tasks())

    def list_ready_tasks(self, *, limit: int) -> list[TaskRecord]:
        with self._transaction() as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE status='queued' "
                                "ORDER BY priority DESC,id LIMIT ?", (limit,)).fetchall()
        return [self._row_to_task(row) for row in rows]

    def claim(self, owner, max_concurrency, lease_seconds, channel_limits, *, now=None):
        now = time.time() if now is None else now
        with self._transaction(write=True) as conn:
            if conn.execute("SELECT value FROM settings WHERE key='desired_state'").fetchone()[0] != "running":
                return []
            active = conn.execute("SELECT * FROM tasks WHERE status IN (?,?) OR lease_owner IS NOT NULL", ACTIVE).fetchall()
            active_slots = {}
            for row in active:
                channel = row["channel"]
                active_slots[channel] = active_slots.get(channel, 0) + json.loads(row["payload_json"]).get("slots", 1)
            available = max_concurrency - sum(active_slots.values())
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status='queued' OR "
                "(status='backing_off' AND CAST(next_run_at AS REAL)<=?) ORDER BY priority DESC,id",
                (now,)).fetchall()
            holds = {row[0] for row in conn.execute("SELECT channel FROM channel_holds "
                      "WHERE until_at IS NULL OR until_at>?", (now,))}
            holds.update(row[0] for row in conn.execute(
                "SELECT channel FROM provider_faults WHERE failure_count>=count_limit OR deadline<=?", (now,)))
            claimed = []
            for row in rows:
                if available < 1:
                    break
                task = self._row_to_task(row)
                slots = task.payload.get("slots", 1)
                channel = task.channel
                if channel in holds:
                    continue
                if slots > min(available, channel_limits.get(channel, max_concurrency) -
                               active_slots.get(channel, 0)):
                    continue
                if task.payload.get("session_id") and any(
                    item["session_id"] == task.payload["session_id"] for item in active
                ):
                    continue
                claim = task.payload.get("claim")
                if claim and claim["deadline"] <= now:
                    conn.execute("UPDATE tasks SET status='exhausted', failure_reason='claim_deadline' "
                                 "WHERE id=?", (task.id,))
                    self._event(conn, "claim_deadline", task.id)
                    continue
                dependency_states = [
                    conn.execute("SELECT status FROM tasks WHERE id=?", (dep,)).fetchone()[0]
                    for dep in task.payload.get("dependencies", [])
                ]
                if any(status in DEPENDENCY_FAILURES for status in dependency_states):
                    conn.execute("UPDATE tasks SET status='dependency_blocked', "
                                 "failure_reason='dependency has no validated result' WHERE id=?", (task.id,))
                    self._event(conn, "dependency_blocked", task.id)
                    continue
                if any(status != "succeeded" for status in dependency_states):
                    continue
                epoch = task.lease_epoch + 1
                conn.execute("UPDATE tasks SET status='launching',lease_owner=?,lease_epoch=?,"
                             "lease_expires_at=?,first_attempt_at=COALESCE(first_attempt_at,?),"
                             "next_run_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                             (owner, epoch, now + lease_seconds, now, task.id))
                conn.execute("INSERT INTO attempts(task_id,epoch,owner,started_at) VALUES (?,?,?,?)",
                             (task.id, epoch, owner, now))
                self._event(conn, "claimed", task.id, epoch, owner=owner)
                claimed_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task.id,)).fetchone()
                claimed.append(self._row_to_task(claimed_row))
                active.append(claimed_row)
                available -= slots
                active_slots[channel] = active_slots.get(channel, 0) + slots
            return claimed

    def bind_process(self, task, pid, identity, log_path):
        with self._transaction(write=True) as conn:
            cursor = conn.execute("UPDATE tasks SET status='running',updated_at=CURRENT_TIMESTAMP "
                                  "WHERE id=? AND lease_epoch=? AND lease_owner=? AND status='launching'",
                                  (task.id, task.lease_epoch, task.lease_owner))
            if not cursor.rowcount:
                return False
            conn.execute("UPDATE attempts SET pid=?,process_identity=?,log_path=? WHERE task_id=? AND epoch=?",
                         (pid, identity, str(log_path), task.id, task.lease_epoch))
            if task.payload.get("external_delivery"):
                body = json.dumps(task.payload, sort_keys=True, separators=(",", ":")).encode()
                digest = hashlib.sha256(body).hexdigest()
                message_id = f"task-{task.id}"
                conn.execute("INSERT INTO outbox VALUES (?,?,?,?,?,'armed',NULL) "
                             "ON CONFLICT(message_id) DO UPDATE SET epoch=excluded.epoch,status='armed' "
                             "WHERE body_sha256=excluded.body_sha256 AND status='provider_rejected'",
                             (message_id, task.id, task.lease_epoch, task.channel, digest))
                outbox = conn.execute("SELECT epoch, body_sha256, status FROM outbox WHERE message_id=?",
                                      (message_id,)).fetchone()
                if (outbox["epoch"], outbox["body_sha256"], outbox["status"]) != (
                        task.lease_epoch, digest, "armed"):
                    raise RuntimeError("external payload is neither fresh nor explicitly rejected")
            self._event(conn, "process_bound", task.id, task.lease_epoch, pid=pid, identity=identity)
            return True

    def renew(self, task, expires_at):
        with self._transaction(write=True) as conn:
            conn.execute("UPDATE tasks SET lease_expires_at=? WHERE id=? AND lease_epoch=? "
                         "AND lease_owner=? AND status='running'",
                         (expires_at, task.id, task.lease_epoch, task.lease_owner))

    def complete(self, task, status, reason, *, retry_at=None, log_path=None, log_sha=None,
                 channel_until=None, exit_receipt=None, shared_budget=None):
        if task.lease_epoch > 0 and task.lease_owner is None:
            return False
        with self._transaction(write=True) as conn:
            current = conn.execute("SELECT status FROM tasks WHERE id=? AND lease_epoch=? "
                                   "AND lease_owner IS ?", (task.id, task.lease_epoch, task.lease_owner)).fetchone()
            if current is None:
                return False
            applied = current["status"] in ACTIVE
            if task.payload.get("external_delivery"):
                outbox_status = "provider_rejected" if reason == "http_429" else "send_unknown"
                conn.execute("UPDATE outbox SET status=? WHERE task_id=? AND epoch=? AND status='armed'",
                             (outbox_status, task.id, task.lease_epoch))
                if status is TaskStatus.UNKNOWN_DELIVERY and current["status"] in {"paused", "canceled"}:
                    conn.execute("UPDATE tasks SET failure_reason='unknown_delivery' WHERE id=?", (task.id,))
            if applied and shared_budget is not None and reason in {"http_429", "stream_disconnect"}:
                now = time.time()
                count_limit, max_elapsed = shared_budget
                conn.execute("INSERT INTO provider_faults VALUES (?,?,?,?,?,?,?) "
                             "ON CONFLICT(channel,reason) DO UPDATE SET last_at=excluded.last_at,"
                             "failure_count=provider_faults.failure_count+1",
                             (task.channel, reason, now, now, 1, now + max_elapsed, count_limit))
                self._event(conn, "shared_failure", task.id, task.lease_epoch,
                            channel=task.channel, reason=reason)
            if applied and reason is None:
                # A success which was already in flight before a new fault is not a health probe.
                conn.execute("DELETE FROM provider_faults WHERE channel=? AND last_at<="
                             "(SELECT started_at FROM attempts WHERE task_id=? AND epoch=?)",
                             (task.channel, task.id, task.lease_epoch))
            if applied and (reason == "auth_blocked" or (reason == "http_429" and channel_until)):
                conn.execute("INSERT INTO channel_holds VALUES (?,?,?,?) "
                             "ON CONFLICT(channel) DO UPDATE SET reason=excluded.reason,"
                             "until_at=excluded.until_at,task_id=excluded.task_id "
                             "WHERE channel_holds.until_at IS NOT NULL AND "
                             "(excluded.until_at IS NULL OR excluded.until_at > channel_holds.until_at)",
                             (task.channel, reason, channel_until, task.id))
            if applied:
                conn.execute("UPDATE tasks SET status=?,failure_reason=?,next_run_at=?,lease_owner=NULL,"
                             "lease_expires_at=NULL,attempt_count=attempt_count+?,"
                             "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                             (status.value, reason, retry_at, int(reason is not None), task.id))
            else:
                conn.execute("UPDATE tasks SET lease_owner=NULL,lease_expires_at=NULL WHERE id=?", (task.id,))
            outcome = status.value if applied else current["status"]
            conn.execute("UPDATE attempts SET finished_at=?,outcome=?,reason=?,"
                         "log_path=COALESCE(?,log_path),log_sha256=? WHERE task_id=? AND epoch=? "
                         "AND finished_at IS NULL", (time.time(), outcome, reason, log_path, log_sha,
                                                     task.id, task.lease_epoch))
            if log_path and log_sha:
                conn.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?, 'attempt_log', ?,?)",
                             (task.id, task.lease_epoch, log_path, log_sha))
            if exit_receipt:
                conn.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?, 'guard_exit', ?,?)",
                             (task.id, task.lease_epoch, *exit_receipt))
            self._event(conn, "attempt_finished", task.id, task.lease_epoch, outcome=outcome, reason=reason)
            return applied

    def clear_provider_fault(self, receipt, receipt_sha256):
        """Apply the operator's independently obtained provider-health evidence once for this incident."""
        raw = Path(receipt).read_bytes()
        if hashlib.sha256(raw).hexdigest() != receipt_sha256:
            raise ValueError("health evidence digest changed")
        data = json.loads(raw)
        with self._transaction(write=True) as conn:
            row = conn.execute("SELECT last_at FROM provider_faults WHERE channel=? AND reason=?",
                               (data["channel"], data["reason"])).fetchone()
            if row is None or data["last_failure_at"] != row[0]:
                return False
            if (data.get("provider_status") != "recovered" or not data.get("source", "").strip()
                    or not row[0] < data["observed_at"] <= time.time()):
                raise ValueError("missing newer provider health observation")
            self._event(conn, "shared_failure_recovered", channel=data["channel"], reason=data["reason"],
                        receipt=str(Path(receipt).resolve()), sha256=receipt_sha256)
            conn.execute("DELETE FROM provider_faults WHERE channel=? AND reason=?",
                         (data["channel"], data["reason"]))
            return True

    def accept_exact_replay(self, task_id, epoch, *, receipt_path, frozen_input, verifier_source):
        """Accept a scoped replay from a trusted local checker, with no IPC route."""
        receipt_path = Path(receipt_path).resolve(strict=True)
        receipt_bytes = receipt_path.read_bytes()
        if len(receipt_bytes) > 65_536:
            raise ValueError("verification receipt exceeds 64 KiB")
        receipt = json.loads(receipt_bytes)
        if not isinstance(receipt, dict):
            raise ValueError("verification receipt must be an object")
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        input_sha = hashlib.sha256(Path(frozen_input).read_bytes()).hexdigest()
        verifier_sha = hashlib.sha256(Path(verifier_source).read_bytes()).hexdigest()
        role = receipt.get("role")
        if (receipt.get("schema") != "supervisor-exact-replay-v1" or
                receipt.get("scope") != "fixed-input-only" or receipt.get("verdict") != "accept" or
                receipt.get("task_id") != task_id or receipt.get("epoch") != epoch or
                receipt.get("input_manifest_hash") != input_sha or
                receipt.get("verifier_sha256") != verifier_sha or not isinstance(role, str) or not role):
            raise ValueError("verification receipt does not match the replay scope and inputs")
        with self._transaction() as conn:
            artifact = conn.execute("SELECT path,sha256 FROM artifacts WHERE task_id=? AND epoch=? "
                                    "AND kind='attempt_log'", (task_id, epoch)).fetchone()
        if artifact is None or artifact["sha256"] != receipt.get("artifact_sha256"):
            raise ValueError("verification receipt does not match the original attempt")
        with Path(artifact["path"]).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != artifact["sha256"]:
                raise ValueError("original attempt bytes changed")
        with self._transaction(write=True) as conn:
            task = conn.execute("SELECT status,lease_epoch,payload_json FROM tasks WHERE id=?",
                                (task_id,)).fetchone()
            if task is None or task["lease_epoch"] != epoch:
                raise ValueError("verification epoch is no longer current")
            claim = json.loads(task["payload_json"]).get("claim")
            if (claim is None or claim["input_manifest_hash"] != input_sha or
                    claim["claim_id"] != receipt.get("claim_id") or claim["role"] == role):
                raise ValueError("verification does not match the original claim or independent role")
            prior = conn.execute("SELECT receipt_sha256 FROM reviews WHERE task_id=? AND epoch=? "
                                 "AND role=?", (task_id, epoch, role)).fetchone()
            if prior:
                if prior[0] == receipt_sha and task["status"] == "succeeded":
                    return False
                raise ValueError("the first same-role review is immutable")
            if task["status"] != "verify_queued":
                raise ValueError("task is not awaiting verification")
            conn.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?,?,'accept')",
                         (task_id, epoch, role, claim["claim_id"], artifact["sha256"],
                          str(receipt_path), receipt_sha))
            conn.execute("UPDATE tasks SET status='succeeded', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (task_id,))
            self._event(conn, "fixed_input_replay_accepted", task_id, epoch, receipt_sha256=receipt_sha,
                        input_manifest_hash=input_sha, verifier_sha256=verifier_sha)
        return True

    def desired_state(self):
        with self._transaction() as conn:
            return conn.execute("SELECT value FROM settings WHERE key='desired_state'").fetchone()[0]

    def apply_command(self, command_id, command):
        body = json.dumps(command, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self._transaction(write=True) as conn:
            prior = conn.execute("SELECT * FROM inbox WHERE command_id=?", (command_id,)).fetchone()
            if prior:
                if prior["body_sha256"] == digest:
                    return json.loads(prior["receipt_json"])
                cursor = conn.execute("INSERT OR IGNORE INTO inbox_conflicts VALUES (?,?,?)",
                                      (command_id, digest, body))
                if cursor.rowcount:
                    self._event(conn, "command_conflict", command_id=command_id, sha256=digest)
                return {"status": "conflict"}
            try:
                receipt = self._apply_command(conn, command)
            except (KeyError, ValueError, TypeError) as exc:
                receipt = {"status": "rejected", "reason": str(exc)}
            conn.execute("INSERT INTO inbox VALUES (?,?,?,?)",
                         (command_id, digest, body, json.dumps(receipt)))
            self._event(conn, "command_committed", receipt.get("task_id"),
                        command_id=command_id, status=receipt["status"])
            return receipt

    def _apply_command(self, conn, command):
        action = command["type"]
        if action == "submit":
            payload = command["payload"]
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            task_id = self._create_task(
                conn, kind=TaskKind(command["kind"]), cwd=command["cwd"], payload=payload,
                priority=int(command["priority"]), session_id=payload.get("session_id"))
            return {"status": "accepted", "task_id": task_id}
        if action == "desired_state":
            desired = command["value"]
            if desired not in {"running", "paused", "stopped"}:
                raise ValueError("invalid desired state")
            conn.execute("UPDATE settings SET value=? WHERE key='desired_state'", (desired,))
            return {"status": "accepted", "value": desired}
        if action not in {"pause", "cancel", "resume"}:
            raise ValueError("unknown command")
        task_id = int(command["task_id"])
        old = conn.execute("SELECT status,lease_owner,channel FROM tasks WHERE id=?", (task_id,)).fetchone()
        if old is None:
            raise ValueError("unknown task")
        if action == "resume":
            unresolved = conn.execute("SELECT 1 FROM outbox WHERE task_id=? "
                                      "AND status IN ('armed','send_unknown')", (task_id,)).fetchone()
            if old["status"] not in RETRYABLE_OPERATOR or old["lease_owner"] is not None or unresolved:
                raise ValueError("task is not eligible to resume")
            if old["status"] == "auth_blocked":
                conn.execute("DELETE FROM channel_holds WHERE channel=? AND reason='auth_blocked'",
                             (old["channel"],))
            status = "queued"
        else:
            if old["status"] not in RELEASABLE:
                raise ValueError("task is not eligible for pause/cancel")
            status = {"cancel": "canceled", "pause": "paused"}[action]
        conn.execute("UPDATE tasks SET status=?,next_run_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                     (status, task_id))
        return {"status": "accepted", "task_id": task_id, "task_status": status}

    def transition_task(self, task_id, status, *, lease_owner=None):
        with self._transaction(write=True) as conn:
            conn.execute("UPDATE tasks SET status=?,lease_owner=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (status.value, lease_owner, task_id))

    def set_backoff(self, task_id, run_at_epoch):
        with self._transaction(write=True) as conn:
            conn.execute("UPDATE tasks SET status='backing_off',next_run_at=?,lease_owner=NULL,"
                         "updated_at=CURRENT_TIMESTAMP WHERE id=?", (run_at_epoch, task_id))

    def increment_attempt_count(self, task_id):
        with self._transaction(write=True) as conn:
            conn.execute("UPDATE tasks SET attempt_count=attempt_count+1,updated_at=CURRENT_TIMESTAMP "
                         "WHERE id=?", (task_id,))

    def has_task_for_session(self, session_id):
        with self._transaction() as conn:
            return conn.execute("SELECT 1 FROM tasks WHERE session_id=? LIMIT 1", (session_id,)).fetchone() is not None

    @staticmethod
    def _row_to_task(row):
        return TaskRecord(
            id=row["id"], kind=TaskKind(row["kind"]), status=TaskStatus(row["status"]),
            cwd=row["cwd"], payload=json.loads(row["payload_json"]), priority=row["priority"],
            lease_owner=row["lease_owner"], attempt_count=row["attempt_count"],
            lease_epoch=row["lease_epoch"], lease_expires_at=row["lease_expires_at"],
            first_attempt_at=row["first_attempt_at"], failure_reason=row["failure_reason"],
            channel=row["channel"],
        )
