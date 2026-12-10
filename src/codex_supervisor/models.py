from dataclasses import dataclass
from enum import Enum
from typing import Any


class TaskKind(str, Enum):
    EXEC_PROMPT = "exec_prompt"
    RESUME_SESSION = "resume_session"


class TaskStatus(str, Enum):
    QUEUED = "queued"
    LAUNCHING = "launching"
    RUNNING = "running"
    BACKING_OFF = "backing_off"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    EXECUTION_COMPLETE = "execution_complete"
    VERIFY_QUEUED = "verify_queued"
    AUTH_BLOCKED = "auth_blocked"
    EXHAUSTED = "exhausted"
    UNKNOWN_DELIVERY = "unknown_delivery"
    DEPENDENCY_BLOCKED = "dependency_blocked"
    FAILED = "failed"
    CANCELED = "canceled"


@dataclass(frozen=True)
class TaskRecord:
    id: int
    kind: TaskKind
    status: TaskStatus
    cwd: str
    payload: dict[str, Any]
    priority: int
    lease_owner: str | None
    attempt_count: int
    lease_epoch: int = 0
    lease_expires_at: float | None = None
    first_attempt_at: float | None = None
    failure_reason: str | None = None
    channel: str = "codex"
