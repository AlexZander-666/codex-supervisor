from pathlib import Path

from codex_supervisor.log_parser import SessionFinding, classify_session_file


class SessionMonitor:
    def __init__(self, sessions_root: Path) -> None:
        self.sessions_root = sessions_root
        self.seen_keys: set[str] = set()

    def scan(self) -> list[SessionFinding]:
        findings = []
        for session_file in self.sessions_root.rglob("*.jsonl"):
            try:
                finding = classify_session_file(session_file)
            except (FileNotFoundError, PermissionError):
                continue
            if (finding is None or not finding.session_id or not finding.cwd or
                    finding.reason not in {"http_429", "stream_disconnect"}):
                continue
            if finding.incident_key in self.seen_keys:
                continue
            findings.append(finding)
            self.seen_keys.add(finding.incident_key)
        return findings
