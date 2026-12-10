import json
import os
from pathlib import Path
import re
import time
import uuid


class CommandInbox:
    def __init__(self, inbox_dir: Path) -> None:
        self.inbox_dir = inbox_dir
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def write_command(self, command: dict) -> Path:
        command = dict(command)
        command.setdefault("command_id", uuid.uuid4().hex)
        self.validate_id(command["command_id"])
        temp_path = self.inbox_dir / f".{uuid.uuid4().hex}.tmp"
        final_path = self.inbox_dir / f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
        with temp_path.open("x", encoding="utf-8") as stream:
            json.dump(command, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(final_path)
        self._sync_directory(self.inbox_dir)
        return final_path

    def pending(self):
        return sorted(self.inbox_dir.glob("*.json"))

    @staticmethod
    def load(path):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("command must be a JSON object")
        command_id = data.pop("command_id", path.stem)
        CommandInbox.validate_id(command_id)
        return command_id, data

    @staticmethod
    def validate_id(command_id):
        if not isinstance(command_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", command_id):
            raise ValueError("invalid command_id")

    def acknowledge(self, path, *, quarantine=False):
        if quarantine:
            location = self.inbox_dir / "quarantine"
            location.mkdir(exist_ok=True)
            path.replace(location / path.name)
            self._sync_directory(location)
        else:
            path.unlink(missing_ok=True)
        self._sync_directory(self.inbox_dir)

    def read_next_command(self) -> dict | None:
        files = self.pending()
        if not files:
            return None
        _, command = self.load(files[0])
        self.acknowledge(files[0])
        return command

    @staticmethod
    def _sync_directory(path):
        if os.name == "posix":
            handle = os.open(path, os.O_DIRECTORY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
