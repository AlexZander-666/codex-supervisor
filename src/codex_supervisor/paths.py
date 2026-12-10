from pathlib import Path

from codex_supervisor.config import SupervisorConfig


def commands_dir(config: SupervisorConfig) -> Path:
    return config.data_dir / "commands"


def logs_dir(config: SupervisorConfig) -> Path:
    return config.data_dir / "logs"


def state_db_path(config: SupervisorConfig) -> Path:
    return config.data_dir / "supervisor.db"


def task_log_paths(data_dir: Path, task_id: int) -> list[Path]:
    logs = data_dir / "logs"
    legacy = logs / f"task-{task_id}.jsonl"
    paths = [legacy] if legacy.exists() else []
    attempts = (logs / f"task-{task_id}").glob("attempt-*.jsonl")
    paths.extend(sorted(attempts, key=lambda path: int(path.stem.split("-")[1])))
    return paths
