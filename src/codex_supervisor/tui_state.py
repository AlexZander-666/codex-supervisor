from dataclasses import dataclass
import json
from pathlib import Path

from codex_supervisor.models import TaskRecord
from codex_supervisor.paths import task_log_paths
from codex_supervisor.state import StateStore


ACTIVE_STATUSES = {"launching", "running", "backing_off"}


@dataclass(frozen=True)
class TaskSnapshot:
    task_id: int
    status: str
    stage: str
    current_command: str
    recent_output: str
    retry_count: int
    error: str


def build_task_snapshot(task: TaskRecord, log_path: Path) -> TaskSnapshot:
    stage = "idle"
    current_command = ""
    recent_lines: list[str] = []
    error = task.failure_reason or ""

    if log_path.exists():
        for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                data = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            item = data.get("item", {})
            payload = data.get("payload", {})
            if data.get("type") == "item.started" and item.get("type") == "command_execution":
                stage = "command_execution"
                current_command = item.get("command", "")
            if data.get("type") == "item.completed" and item.get("type") == "agent_message":
                recent_lines.append(item.get("text", ""))
                recent_lines = recent_lines[-8:]
            if data.get("type") == "event_msg" and payload.get("type") == "error":
                error = payload.get("message", "")

    return TaskSnapshot(
        task_id=task.id,
        status=task.status.value,
        stage=stage,
        current_command=current_command,
        recent_output="\n".join(recent_lines),
        retry_count=task.attempt_count,
        error=error,
    )


def load_task_snapshots(store: StateStore, data_dir: Path) -> list[TaskSnapshot]:
    snapshots = []
    for task in store.list_tasks(limit=200):
        paths = task_log_paths(data_dir, task.id)
        log_path = paths[-1] if paths else data_dir / "logs" / f"task-{task.id}.jsonl"
        snapshots.append(build_task_snapshot(task, log_path))
    return sorted(
        snapshots,
        key=lambda item: (item.status not in ACTIVE_STATUSES, -item.task_id),
    )
