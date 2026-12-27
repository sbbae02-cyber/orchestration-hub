"""In-memory backend used by tests and local dry-runs."""

from __future__ import annotations

import copy
import threading
from typing import Any


class FakeChannel:
    def __init__(self, tasks=None, *, name="fake", list_error=None):
        self.name = name
        self.tasks = copy.deepcopy(list(tasks or []))
        self.list_error = list_error
        self.read_count = 0
        self._lock = threading.Lock()

    def list_tasks(self) -> list[dict[str, str]]:
        self.read_count += 1
        if self.list_error:
            raise self.list_error
        with self._lock:
            return copy.deepcopy(self.tasks)

    def claim(self, task_id: str, expected_status: str, running: str) -> bool:
        return self._swap_status(task_id, expected_status, running)

    def mark_stale(self, task_id: str, expected_status: str, stale: str) -> bool:
        return self._swap_status(task_id, expected_status, stale)

    def _swap_status(self, task_id: str, expected_status: str, new_status: str) -> bool:
        with self._lock:
            for row in self.tasks:
                if row.get("Id") == task_id:
                    if row.get("Status", "").lower() != expected_status.lower():
                        return False
                    row["Status"] = new_status
                    return True
        return False

    def finish(self, task_id: str, status: str, reply: str, result: str) -> None:
        with self._lock:
            row = self._find(task_id)
            row["Reply"] = reply
            row["Result"] = result
            row["Status"] = status

    def create_task(self, fields: dict[str, Any]) -> str:
        with self._lock:
            new_id = str(fields.get("Id") or self._next_id())
            row = {key: str(value or "") for key, value in fields.items()}
            row["Id"] = new_id
            self.tasks.append(row)
            return new_id

    def _find(self, task_id: str) -> dict[str, str]:
        for row in self.tasks:
            if row.get("Id") == task_id:
                return row
        raise KeyError(task_id)

    def _next_id(self) -> int:
        numeric = [int(t["Id"]) for t in self.tasks if str(t.get("Id", "")).isdigit()]
        return max(numeric, default=0) + 1
