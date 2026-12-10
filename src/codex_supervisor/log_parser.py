from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class SessionFinding:
    session_id: str
    cwd: str
    reason: str
    message: str
    incident_key: str = ""
    retry_after: float | None = None


HTTP_ERROR = re.compile(r"\b(?:HTTP(?:/\d(?:\.\d)?)?\s+|status(?: code)?[:= ]+)?(429|401|403)\s+"
                        r"(?:Too Many Requests|Unauthorized|Forbidden)\b", re.I)
RETRY_AFTER = re.compile(r"\bRetry-After:\s*([^\r\n;]+)", re.I)


def retry_after_seconds(value):
    if value is None:
        return None
    try:
        seconds = int(value)
    except (ValueError, TypeError):
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds)


def classify_session_file(session_path: Path) -> SessionFinding | None:
    """Recognize the actual execution error messages, never assistant prose."""
    session_id = ""
    cwd = ""
    pending_recovery = None
    with session_path.open(encoding="utf-8", errors="replace") as stream:
        for line_number, raw_line in enumerate(stream, 1):
            try:
                event = json.loads(raw_line)
            except (json.JSONDecodeError, TypeError):
                event = None
            event_type = event.get("type") if isinstance(event, dict) else None
            payload = event.get("payload", {}) if isinstance(event, dict) else {}
            if not isinstance(payload, dict):
                continue
            if event_type == "session_meta":
                session_id = payload.get("id", "")
                cwd = payload.get("cwd", "")
            if event_type == "event_msg" and payload.get("type") == "task_complete":
                pending_recovery = None
            if event_type in {"error", "turn.failed"}:
                error = event.get("error", event)
                message = error.get("message", "") if isinstance(error, dict) else ""
                headers = error.get("headers", {}) if isinstance(error, dict) else {}
            elif event_type == "event_msg" and payload.get("type") == "error":
                message = payload.get("message", "")
                headers = payload.get("headers", {})
            elif event is None and raw_line.startswith(("Error:", "ERROR:", "HTTP/")):
                message = raw_line
                headers = {}
            else:
                continue
            if not isinstance(message, str):
                continue
            status = HTTP_ERROR.search(message)
            reason = None
            if status:
                reason = "http_429" if status.group(1) == "429" else "auth_blocked"
            elif "stream disconnected before completion" in message:
                reason = "stream_disconnect"
            elif message in {"unknown_delivery", "send_unknown"}:
                reason = "unknown_delivery"
            if reason is None:
                continue
            limit = None
            if isinstance(headers, dict):
                limit = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
            if limit is None and (match := RETRY_AFTER.search(message)):
                limit = match.group(1)
            key = hashlib.sha256(f"{session_id}:{line_number}:{raw_line}".encode()).hexdigest()
            pending_recovery = SessionFinding(session_id, cwd, reason, message, key,
                                               retry_after_seconds(limit))
    return pending_recovery
