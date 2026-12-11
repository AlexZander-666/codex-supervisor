from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil


@dataclass(frozen=True)
class SupervisorConfig:
    project_root: Path
    data_dir: Path
    codex_home: Path
    max_concurrency: int = 2
    monitor_interval_seconds: float = 15
    scheduler_interval_seconds: float = 2
    retry_base_seconds: float = 30
    retry_cap_seconds: float = 600
    codex_bin: str = "codex"
    shared_failure_limit: int = 3
    shared_failure_seconds: float = 3600
    max_attempts: int = 5
    retry_budget_seconds: float = 3600
    worker_timeout_seconds: float = 1200
    lease_seconds: float = 30
    monitor_sessions: bool = False
    channel_limits: dict[str, int] = field(default_factory=dict)
    channel_commands: dict[str, str] = field(default_factory=dict)
    minimum_disk_free: int = 128 * 1024 * 1024
    minimum_memory_free: int = 128 * 1024 * 1024


def load_config(project_root: Path) -> SupervisorConfig:
    data_dir = Path(os.environ.get("CODEX_SUPERVISOR_DATA_DIR", project_root / "data"))
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    codex_bin = os.environ.get("CODEX_SUPERVISOR_CODEX_BIN")
    if codex_bin is None:
        appdata = os.environ.get("APPDATA")
        appdata_shim = Path(appdata) / "npm" / "codex.cmd" if appdata else None
        if appdata_shim and appdata_shim.is_file():
            codex_bin = str(appdata_shim)
        elif os.name == "posix" and (Path.home() / ".local/bin/spark-task-codex").is_file():
            codex_bin = str(Path.home() / ".local/bin/spark-task-codex")
        else:
            codex_bin = shutil.which("codex") or shutil.which("codex.cmd") or "codex"
    prefix = "CODEX_SUPERVISOR_"
    config = SupervisorConfig(
        project_root=project_root, data_dir=data_dir, codex_home=codex_home,
        codex_bin=codex_bin,
        max_concurrency=int(os.environ.get(prefix + "MAX_CONCURRENCY", "2")),
        scheduler_interval_seconds=float(os.environ.get(prefix + "TICK_SECONDS", "2")),
        retry_base_seconds=float(os.environ.get(prefix + "RETRY_BASE_SECONDS", "30")),
        retry_cap_seconds=float(os.environ.get(prefix + "RETRY_CAP_SECONDS", "600")),
        shared_failure_limit=int(os.environ.get(prefix + "SHARED_FAILURE_LIMIT", "3")),
        shared_failure_seconds=float(os.environ.get(prefix + "SHARED_FAILURE_SECONDS", "3600")),
        max_attempts=int(os.environ.get(prefix + "MAX_ATTEMPTS", "5")),
        retry_budget_seconds=float(os.environ.get(prefix + "RETRY_BUDGET_SECONDS", "3600")),
        worker_timeout_seconds=float(os.environ.get(prefix + "WORKER_TIMEOUT_SECONDS", "1200")),
        lease_seconds=float(os.environ.get(prefix + "LEASE_SECONDS", "30")),
        monitor_sessions=os.environ.get(prefix + "MONITOR_SESSIONS") == "1",
        channel_limits=json.loads(os.environ.get(prefix + "CHANNEL_LIMITS", "{}")),
        channel_commands=json.loads(os.environ.get(prefix + "CHANNEL_COMMANDS", "{}")),
        minimum_disk_free=int(os.environ.get(prefix + "MINIMUM_DISK_FREE", str(128 * 1024 * 1024))),
        minimum_memory_free=int(os.environ.get(prefix + "MINIMUM_MEMORY_FREE", str(128 * 1024 * 1024))),
    )
    if min(config.max_concurrency, config.scheduler_interval_seconds, config.retry_base_seconds,
           config.retry_cap_seconds, config.max_attempts, config.retry_budget_seconds, config.shared_failure_limit,
           config.shared_failure_seconds, config.worker_timeout_seconds) <= 0 or config.lease_seconds <= config.scheduler_interval_seconds * 2:
        raise ValueError("invalid concurrency, time limit, or lease configuration")
    if not all(isinstance(key, str) and type(limit) is int and limit >= 0
               for key, limit in config.channel_limits.items()):
        raise ValueError("channel limits must be nonnegative integers")
    if not all(isinstance(key, str) and isinstance(path, str) and Path(path).is_absolute()
               for key, path in config.channel_commands.items()):
        raise ValueError("channel commands must be absolute paths")
    return config
