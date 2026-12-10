from dataclasses import dataclass, field
from datetime import datetime, timezone

from codex_supervisor.models import TaskRecord
from codex_supervisor.state import StateStore


@dataclass
class Scheduler:
    store: StateStore
    max_concurrency: int
    lease_owner: str
    lease_seconds: float = 30
    channel_limits: dict[str, int] = field(default_factory=dict)

    def claim_ready_tasks(self) -> list[TaskRecord]:
        return self.store.claim(self.lease_owner, self.max_concurrency,
                                self.lease_seconds, self.channel_limits)

    def mark_backoff(self, task_id: int, seconds: int) -> None:
        run_at = datetime.now(timezone.utc).timestamp() + seconds
        self.store.set_backoff(task_id, run_at)
