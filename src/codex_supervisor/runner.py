from dataclasses import dataclass
from pathlib import Path
import json
import os
import subprocess
import sys

from codex_supervisor.config import SupervisorConfig
from codex_supervisor.models import TaskKind


def build_codex_command(
    *, config: SupervisorConfig, task_kind: TaskKind, cwd: str, payload: dict,
) -> list[str]:
    channel = payload.get("channel", "codex")
    if channel != "codex":
        adapter = config.channel_commands.get(channel)
        if adapter is None:
            raise ValueError(f"no executable configured for channel {channel}")
        args = [adapter, task_kind.value, payload["prompt"]]
        if task_kind is TaskKind.RESUME_SESSION:
            args.append(payload["session_id"])
        return args
    fake_script = os.environ.get("CODEX_SUPERVISOR_FAKE_CODEX_SCRIPT")
    if fake_script:
        if task_kind is TaskKind.EXEC_PROMPT:
            return [config.codex_bin, fake_script, "exec", payload["prompt"]]
        return [config.codex_bin, fake_script, "resume", payload["session_id"], payload["prompt"]]
    if task_kind is TaskKind.EXEC_PROMPT:
        return [config.codex_bin, "exec", "--json", "--skip-git-repo-check", "-C",
                cwd, payload["prompt"]]
    return [config.codex_bin, "exec", "resume", "--json", "--skip-git-repo-check",
            payload["session_id"], payload["prompt"]]


@dataclass
class Worker:
    process: subprocess.Popen
    gate: int | None

    def release(self):
        if self.gate is not None:
            os.write(self.gate, b"1")

    def close_gate(self):
        if self.gate is not None:
            os.close(self.gate)
            self.gate = None


def launch_task(
    *, config: SupervisorConfig, task_kind: TaskKind, cwd: str, payload: dict,
    log_path: Path,
    exit_token: str,
) -> Worker:
    command = build_codex_command(config=config, task_kind=task_kind, cwd=cwd, payload=payload)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps({"source": "supervisor", "type": "launch",
                                 "task_kind": task_kind.value, "cwd": cwd, "command": command},
                                separators=(",", ":")) + "\n")
        handle.flush()
        if not sys.platform.startswith("linux"):
            # Windows retains foreground compatibility; hard-death worker containment is Spark-only.
            return Worker(subprocess.Popen(command, cwd=cwd, stdout=handle,
                                          stderr=subprocess.STDOUT), None)
        read_fd, write_fd = os.pipe()
        try:
            script = Path(__file__).with_name("worker_guard.py")
            process = subprocess.Popen([sys.executable, str(script), str(read_fd), str(log_path), exit_token, *command],
                                       cwd=cwd, stdout=handle, stderr=subprocess.STDOUT,
                                       pass_fds=(read_fd,), start_new_session=True)
        except BaseException:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)
    return Worker(process, write_fd)


def process_identity(pid):
    if not sys.platform.startswith("linux"):
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            return None
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot_id}:{stat[19]}"
    except FileNotFoundError:
        return None



def worker_returncode(process):
    if not sys.platform.startswith("linux") or process.returncode is not None:
        return process.poll()
    # Keep the direct child PID allocated until its original group is drained.
    try:
        status = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return process.poll()
    if status is None:
        return None
    return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status


def live_group_members(group):
    if not sys.platform.startswith("linux"):
        return []
    live = []
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            stat = (path / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if stat[0] != "Z" and int(stat[2]) == group and int(stat[3]) == group:
            live.append(int(path.name))
    return live
