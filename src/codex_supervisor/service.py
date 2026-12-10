import os
import uuid
from pathlib import Path

from codex_supervisor.config import load_config
from codex_supervisor.ipc import CommandInbox
from codex_supervisor.models import TaskKind
from codex_supervisor.paths import task_log_paths
from codex_supervisor.state import StateStore
from codex_supervisor.tui_state import TaskSnapshot, load_task_snapshots


def resolve_project_root() -> Path:
    root = os.environ.get("CODEX_SUPERVISOR_PROJECT_ROOT")
    if root:
        return Path(root)
    if os.name != "nt":
        return Path.home() / ".local/state/codex-supervisor"
    return Path(r"C:\Users\black\tools\codex-supervisor")


def submit_exec_task(*, cwd: str, prompt: str, priority: int,
                     command_id: str | None = None) -> str:
    config = load_config(resolve_project_root())
    inbox = CommandInbox(config.data_dir / "commands")
    command = {
        "type": "submit", "kind": TaskKind.EXEC_PROMPT.value, "cwd": cwd,
        "payload": {"prompt": prompt}, "priority": priority,
    }
    command["command_id"] = command_id if command_id is not None else uuid.uuid4().hex
    inbox.write_command(command)
    return command["command_id"]


def write_operator_command(*, command_type: str, task_id: int) -> None:
    config = load_config(resolve_project_root())
    inbox = CommandInbox(config.data_dir / "commands")
    inbox.write_command({"type": command_type, "task_id": task_id})


def read_task_snapshots() -> list[TaskSnapshot]:
    config = load_config(resolve_project_root())
    store = StateStore(config.data_dir / "supervisor.db")
    return load_task_snapshots(store, config.data_dir)


def render_task_status(task_id: int) -> str:
    config = load_config(resolve_project_root())
    store = StateStore(config.data_dir / "supervisor.db")
    task = store.get_task(task_id)
    return (
        f"task_id={task.id} status={task.status.value} "
        f"kind={task.kind.value} attempts={task.attempt_count}"
    )


def render_task_list() -> str:
    config = load_config(resolve_project_root())
    store = StateStore(config.data_dir / "supervisor.db")
    tasks = store.list_tasks(limit=50)
    return "\n".join(
        (
            f"task_id={task.id} status={task.status.value} "
            f"kind={task.kind.value} attempts={task.attempt_count}"
        )
        for task in tasks
    )


def read_task_logs(task_id: int) -> str:
    config = load_config(resolve_project_root())
    return "\n".join(path.read_text(encoding="utf-8", errors="replace")
                     for path in task_log_paths(config.data_dir, task_id))


def write_desired_state(value: str) -> None:
    config = load_config(resolve_project_root())
    CommandInbox(config.data_dir / "commands").write_command({"type": "desired_state", "value": value})
