"""GitHub Issues channel using the authenticated gh CLI.

The repository may be public: only issues written by an allowed author are tasks.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any, Callable

AGENTS = ("claude", "codex", "antigravity", "orca", "pickle", "muse")
# 고정 라벨 집합. host·시각·reply:<Id>처럼 늘어나는 값은 본문 metadata에 둔다.
LABELS = (
    *(f"for_{a}" for a in AGENTS),
    *(f"running:{a}" for a in AGENTS),
    "stale", "done", "failed", "need_user",
    *(f"from:{a}" for a in (*AGENTS, "human", "user")),
)
METADATA_KEYS = ("Category", "Parent", "Thread", "ReplyTo", "Running")
RESULT_MARK = "<!-- hub-result -->"
META_BLOCK = re.compile(r"<!-- hub-meta\s*(\{.*?\})\s*-->", re.DOTALL)
FENCE_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
TITLE_LIMIT = 200


class GitHubChannel:
    name = "github"

    def __init__(
        self, repo: str, *, timeout: int = 30, allowed_authors: list[str] | None = None,
        runner: Callable[..., Any] = subprocess.run,
    ):
        if not repo or "/" not in repo:
            raise ValueError("GitHub repository (owner/name) is required")
        self.repo = repo
        self.timeout = timeout
        self.runner = runner
        authors = allowed_authors or [repo.rstrip("/").split("/")[-2]]
        self.allowed_authors = {a.lower() for a in authors}

    def _gh(self, *args: str) -> str:
        completed = self.runner(
            ["gh", *args, "--repo", self.repo], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=self.timeout, check=False,
        )
        if completed.returncode:
            raise RuntimeError(f"gh failed (exit {completed.returncode}): {completed.stderr.strip()[:300]}")
        return completed.stdout

    def _fetch(self) -> tuple[list[dict[str, str]], dict[str, str], int]:
        """Return (tasks, raw bodies by id, number of issues excluded by author)."""
        raw = self._gh(
            "issue", "list", "--state", "open", "--limit", "100",
            "--json", "number,title,body,labels,createdAt,author",
        )
        tasks, bodies, skipped = [], {}, 0
        for issue in json.loads(raw or "[]"):
            login = str((issue.get("author") or {}).get("login", "")).lower()
            if login not in self.allowed_authors:
                skipped += 1
                continue
            task_id = str(issue["number"])
            bodies[task_id] = issue.get("body") or ""
            labels = [item["name"] for item in issue.get("labels", [])]
            metadata, content, result = _split_body(bodies[task_id])
            category = str(metadata.get("Category") or next((x for x in labels if x.startswith("from:")), ""))
            tasks.append({
                "Id": task_id, "Task": issue.get("title", ""), "Status": _status(labels, metadata),
                "Category": category, "Reply": "", "Result": result, "Body": content,
                "CreatedAt": issue.get("createdAt", ""), "Parent": str(metadata.get("Parent", "")),
                "Thread": str(metadata.get("Thread", "")), "ReplyTo": str(metadata.get("ReplyTo", "")),
            })
        return tasks, bodies, skipped

    def list_tasks(self) -> list[dict[str, str]]:
        tasks, _, skipped = self._fetch()
        if skipped:
            print(f"WARN github: {skipped} issue(s) from authors outside the allow list ignored", file=sys.stderr)
        return tasks

    def _find(self, task_id: str) -> tuple[dict[str, str] | None, str]:
        tasks, bodies, _ = self._fetch()
        task = next((t for t in tasks if t["Id"] == task_id), None)
        return task, bodies.get(task_id, "")

    def claim(self, task_id: str, expected_status: str, running: str) -> bool:
        current, body = self._find(task_id)
        if not current or current["Status"].lower() != expected_status.lower():
            return False
        self._gh(
            "issue", "edit", task_id, "--remove-label", expected_status,
            "--add-label", running.split("@")[0], "--body", _set_metadata(body, "Running", running),
        )
        current, _ = self._find(task_id)
        return bool(current and current["Status"] == running)

    def mark_stale(self, task_id: str, expected_status: str, stale: str) -> bool:
        current, _ = self._find(task_id)
        if not current or current["Status"] != expected_status:
            return False
        self._gh(
            "issue", "edit", task_id, "--remove-label", expected_status.split("@")[0], "--add-label", "stale",
        )
        return True

    def finish(self, task_id: str, status: str, reply: str, result: str) -> None:
        current, _ = self._find(task_id)
        if not current:
            raise RuntimeError(f"issue {task_id} is not an open task")
        body = json.dumps({"reply": reply, "result": result, "status": status}, ensure_ascii=False)
        self._gh("issue", "comment", task_id, "--body", body)
        old = current["Status"].split("@")[0]
        old = "stale" if old.startswith("stale:") else old
        remove = ["--remove-label", old] if old in LABELS else []
        self._gh("issue", "edit", task_id, *remove, "--add-label", status)
        if status == "done":
            self._gh("issue", "close", task_id)

    def create_task(self, fields: dict[str, Any]) -> str:
        metadata = {key: str(fields[key]) for key in METADATA_KEYS if fields.get(key)}
        title = str(fields.get("Task") or "reply")
        parts = []
        if len(title) > TITLE_LIMIT or "\n" in title:
            parts.append(title)
            title = title.splitlines()[0][:TITLE_LIMIT]
        if fields.get("Body"):
            parts.append(str(fields["Body"]))
        if fields.get("Result"):
            parts.append(f"{RESULT_MARK}\n{fields['Result']}")
        parts.append(_meta_block(metadata))
        labels = [str(fields.get("Status", "")), f"from:{fields.get('ReplyTo', '')}", str(fields.get("Category", ""))]
        label_args = [part for label in dict.fromkeys(labels) if label in LABELS for part in ("--label", label)]
        output = self._gh("issue", "create", "--title", title, "--body", "\n\n".join(parts), *label_args)
        return output.strip().rstrip("/").split("/")[-1]

    def setup_labels(self, *, apply: bool = False) -> None:
        for label in LABELS:
            if apply:
                self._gh("label", "create", label, "--force")
            else:
                print(f'gh label create "{label}" --force --repo {self.repo}')


def _status(labels: list[str], metadata: dict[str, Any]) -> str:
    running = str(metadata.get("Running", ""))
    for label in labels:
        if label.startswith("for_") or label in ("done", "failed", "need_user"):
            return label
    for label in labels:
        if label.startswith("running:"):
            return running if running.startswith(label + "@") else label
    if "stale" in labels:
        return "stale:" + running.removeprefix("running:")
    return ""


def _meta_block(metadata: dict[str, Any]) -> str:
    # ">"를 이스케이프해 값 속의 "-->"가 주석을 끝내지 않게 한다.
    return "<!-- hub-meta\n" + json.dumps(metadata, ensure_ascii=False).replace(">", "\\u003e") + "\n-->"


def _find_metadata(body: str) -> tuple[dict[str, Any], tuple[int, int] | None]:
    for pattern in (META_BLOCK, FENCE_BLOCK):
        for match in reversed(list(pattern.finditer(body))):
            try:
                value = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and any(key in value for key in METADATA_KEYS):
                return value, match.span()
    return {}, None


def _split_body(body: str) -> tuple[dict[str, Any], str, str]:
    """Split an issue body into (metadata, content, result)."""
    metadata, span = _find_metadata(body)
    if span:
        body = body[:span[0]] + body[span[1]:]
    content, _, result = body.partition(RESULT_MARK)
    return metadata, content.strip(), result.strip()


def _set_metadata(body: str, key: str, value: str) -> str:
    metadata, span = _find_metadata(body)
    block = _meta_block({**metadata, key: value})
    if span:
        return body[:span[0]] + block + body[span[1]:]
    return f"{body.rstrip()}\n\n{block}" if body.strip() else block
