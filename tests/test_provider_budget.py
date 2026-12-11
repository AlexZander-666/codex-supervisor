import hashlib
import json
import time

from codex_supervisor.models import TaskKind, TaskStatus
from codex_supervisor.state import StateStore


def test_shared_error_survives_fresh_task_ids_restart_and_stale_health(tmp_path):
    store = StateStore(tmp_path/"ledger.db")

    def submit(name, lane):
        return store.create_task(kind=TaskKind.EXEC_PROMPT, cwd=str(tmp_path),
                                 payload={"prompt":name, "channel":lane}, priority=50)

    def take():
        return store.claim("owner", 1, 20, {})

    for label in ("first", "entirely different task"):
        submit(label,"pool-a")
        task, = take()
        assert store.complete(task, TaskStatus.EXHAUSTED, "http_429", shared_budget=(2,3600))
    submit("new task id","pool-a")
    store = StateStore(tmp_path/"ledger.db")
    assert take() == []
    submit("healthy", "pool-b")
    other, = take()
    assert other.channel=="pool-b" and store.complete(other,TaskStatus.EXECUTION_COMPLETE,None)
    with store._transaction() as conn:
        episode=conn.execute("select * from provider_faults").fetchone()
        assert episode["failure_count"] == 2
    evidence=tmp_path/"provider-health.json"
    data={"channel":"pool-a", "reason":"http_429", "last_failure_at":episode["last_at"],
          "observed_at":time.time(), "provider_status":"recovered", "source":"isolated provider fixture"}
    def save():
        raw=json.dumps(data).encode()
        evidence.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()
    data["last_failure_at"] -= 1
    assert not store.clear_provider_fault(evidence, save())
    data["last_failure_at"] = episode["last_at"]
    assert store.clear_provider_fault(evidence, save())
    assert not store.clear_provider_fault(evidence, save())
    current, = take()
    assert current.channel == "pool-a" and current.id != task.id


def test_unknown_send_new_command_preserves_original_and_detects_marker_conflict(tmp_path):
    store = StateStore(tmp_path/"ledger.db")
    def create(prompt, marker, **extra):
        return store.create_task(kind=TaskKind.EXEC_PROMPT, cwd=str(tmp_path),
                                 payload={"prompt":prompt, "channel":"web", "external_marker":marker,
                                          "external_delivery":True, **extra},priority=50)
    first = create("frozen proof question", "stable-1")
    job, = store.claim("leader",1,20,{})
    assert store.bind_process(job,123,"fixture",tmp_path/"log")
    assert store.complete(job,TaskStatus.UNKNOWN_DELIVERY,"unknown_delivery")
    store = StateStore(tmp_path/"ledger.db")
    assert create("frozen proof question", "stable-1") == first
    import pytest
    with pytest.raises(ValueError,match="different frozen"):
        create("changed question","stable-1")
    with pytest.raises(ValueError,match="different frozen"):
        create("frozen proof question","stable-1",attachment_sha256="e" * 64)
    with pytest.raises(ValueError,match="awaiting reconciliation"):
        create("frozen proof question","different-marker")
    assert store.claim("restarted",1,20,{}) == []
