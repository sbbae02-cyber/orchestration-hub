#!/usr/bin/env python3
"""Route one shared task read to local agents through Sheet, GitHub, or fake channels."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from channels import AppsScriptChannel, FakeChannel, GitHubChannel

ALL_AGENTS = {"claude", "codex", "antigravity", "orca", "pickle", "muse"}
SENDERS = ALL_AGENTS | {"human", "user"}
IMMUTABLE_FIELDS = {"Id", "Task", "Category", "CreatedAt"}
IRREVERSIBLE = re.compile(
    r"(?:삭제|지우|결제|구매|송금|예약\s*(?:확정|취소)|공개\s*게시|메시지\s*발송|권한\s*변경|방화벽|포맷|파티션)"
    # 영어는 앞뒤가 알파벳이 아닐 때만. \b는 "delete해"처럼 한글이 붙으면 놓친다.
    r"|(?<![A-Za-z])(?:"
    r"delet(?:e|es|ed|ing|ion)|purchas(?:e|es|ed|ing)|buy|pay|payment|checkout"
    r"|(?:wire|transfer)\s+(?:money|funds)"
    r"|send(?:s|ing)?\s+(?:(?:a|an|the)\s+)?(?:message|e-?mail|mail|sms)s?"
    r"|publish(?:es|ed|ing)?|rm\s+-rf|drop\s+(?:table|database)"
    r"|format\s+(?:the\s+)?(?:disk|drive|volume)"
    r"|(?:cancel|confirm)\s+(?:(?:a|an|the|my)\s+)?(?:reservation|booking)"
    r"|(?:change|grant|revoke)s?\s+(?:\w+\s+)?(?:permission|access)s?"
    r"|firewall|(?:re)?partition|force[- ]push"
    r")(?![A-Za-z])",
    re.IGNORECASE,
)
RUNNING = re.compile(r"^running:([a-z]+)@([^:]*):(.+)$", re.IGNORECASE)
STALE_AFTER = timedelta(minutes=30)
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {f"{p}{n}" for p in ("com", "lpt") for n in range(1, 10)}
REPO_DIR = Path(__file__).resolve().parent
DEFAULT_WORK_ROOT = Path.home() / ".orchestration-hub" / "work"
NOT_RUN = "실행하지 않음"
Runner = Callable[[list[str], str, int, str | None], tuple[int, str, str, bool]]


def parse_result(returncode: int, stdout: str, stderr: str, timed_out: bool) -> tuple[str, str, str]:
    """Parse the last JSON object containing dispatcher result keys."""
    parsed = None
    decoder = json.JSONDecoder()
    text = stdout or ""
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and any(k in value for k in ("reply", "result", "status")):
            parsed = value

    status = str((parsed or {}).get("status", "")).lower()
    if status not in {"done", "failed", "need_user"}:
        status = "done" if returncode == 0 and not timed_out else "failed"
    if returncode != 0 or timed_out:
        status = "failed"
    reply = str((parsed or {}).get("reply", "")).strip()
    result = str((parsed or {}).get("result", "")).strip()
    output = (stdout or "").strip()
    error = (stderr or "").strip()
    if not reply:
        reply = "실행 시간 초과" if timed_out else next((x.strip() for x in output.splitlines() if x.strip()), f"exit {returncode}")
    if not result:
        result = "\n".join(x for x in (output, f"[stderr]\n{error}" if error else "") if x) or "출력 없음"
    return status, reply[:500], result[:12000]


def run_command(command: list[str], prompt: str, timeout: int, cwd: str | None) -> tuple[int, str, str, bool]:
    values = {"prompt": prompt}
    argv = [part.format_map(values) for part in command]
    try:
        completed = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False, shell=False,
        )
        return completed.returncode, completed.stdout, completed.stderr, False
    except subprocess.TimeoutExpired as exc:
        return 124, _decode(exc.stdout), _decode(exc.stderr), True


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def running_status(agent: str, host: str, now: datetime) -> str:
    safe_host = re.sub(r"[^A-Za-z0-9_.-]", "-", host) or "unknown"
    return f"running:{agent}@{safe_host}:{now.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"


def stale_status(status: str, now: datetime) -> str:
    """Return the stale marker for a running status older than 30 minutes, else ''."""
    match = RUNNING.match(status.strip())
    if not match:
        return ""
    try:
        started = datetime.fromisoformat(match.group(3).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if now - started <= STALE_AFTER:
        return ""
    return "stale:" + status.strip()[len("running:"):]


def sender_allowed(task: dict[str, str]) -> bool:
    category = task.get("Category", "").strip()
    if category.startswith("from:"):
        return category[len("from:"):] in SENDERS
    if category.startswith("reply:"):
        origin = category[len("reply:"):]
        reply_to = task.get("ReplyTo", "").strip().lower()
        return bool(origin) and task.get("Parent", "").strip() == origin and reply_to in ALL_AGENTS
    return False


def task_dir(work_root: Path, task_id: str) -> Path | None:
    if not SAFE_ID.fullmatch(task_id) or task_id.lower() in RESERVED_NAMES:
        return None
    return work_root / task_id


class ChannelSelector:
    """Persist the last 20 observations and rank channels by reliability then latency."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            print(f"WARN stats unreadable ({type(exc).__name__}); starting empty", file=sys.stderr)
            return {}

    def rank(self, names: list[str]) -> list[str]:
        data = self.load()

        def score(name: str) -> tuple[float, float, int]:
            item = data.get(name, {})
            samples = item.get("samples", [])[-20:]
            if not samples:
                return (1.0, 0.0, 1 if name == "sheet" else 0)
            success_rate = sum(1 for s in samples if s["ok"]) / len(samples)
            latency = sum(float(s["latency_ms"]) for s in samples if s["ok"]) / max(1, sum(1 for s in samples if s["ok"]))
            return (success_rate, -latency, 1 if name == "sheet" else 0)

        return sorted(names, key=score, reverse=True)

    def record(self, name: str, ok: bool, latency_ms: float) -> None:
        data = self.load()
        item = data.setdefault(name, {"successes": 0, "failures": 0, "samples": []})
        item["successes" if ok else "failures"] = int(item.get("successes" if ok else "failures", 0)) + 1
        item.setdefault("samples", []).append({"ok": ok, "latency_ms": round(latency_ms, 3)})
        item["samples"] = item["samples"][-20:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=self.path.name, suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


class AutoChannel:
    name = "auto"

    def __init__(self, channels: dict[str, Any], selector: ChannelSelector):
        self.channels = channels
        self.selector = selector
        self.active = None

    def list_tasks(self) -> list[dict[str, str]]:
        errors = []
        for name in self.selector.rank(list(self.channels)):
            started = time.perf_counter()
            try:
                tasks = self.channels[name].list_tasks()
            except Exception as exc:  # channel boundary
                self.selector.record(name, False, (time.perf_counter() - started) * 1000)
                errors.append(f"{name}: {type(exc).__name__}")
                continue
            self.selector.record(name, True, (time.perf_counter() - started) * 1000)
            self.active = self.channels[name]
            return tasks
        raise RuntimeError("all channels failed (" + ", ".join(errors) + ")")

    def claim(self, *args: Any) -> bool:
        return self._active().claim(*args)

    def finish(self, *args: Any) -> None:
        self._active().finish(*args)

    def mark_stale(self, *args: Any) -> bool:
        return self._active().mark_stale(*args)

    def create_task(self, *args: Any) -> str:
        return self._active().create_task(*args)

    def _active(self):
        if self.active is None:
            raise RuntimeError("list_tasks must be called before channel mutation")
        return self.active


class Dispatcher:
    def __init__(
        self, channel: Any, agents: dict[str, dict[str, Any]], *, dry_run: bool = False,
        runner: Runner = run_command, timeout: int = 600, work_root: str | Path | None = None,
        host: str | None = None, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.channel = channel
        self.agents = agents
        self.dry_run = dry_run
        self.runner = runner
        self.timeout = timeout
        self.work_root = Path(work_root or DEFAULT_WORK_ROOT).expanduser().resolve()
        if self.work_root == REPO_DIR or REPO_DIR in self.work_root.parents:
            raise ValueError("work root must be outside the repository")
        self.host = host or os.getenv("ORCA_HOST") or socket.gethostname()
        self.clock = clock

    def run_once(self) -> dict[str, Any]:
        tasks = self.channel.list_tasks()
        targets = [t for t in tasks if self._target_agent(t) in self.agents]
        by_agent = Counter(self._target_agent(t) for t in targets)
        summary = {
            "read": len(tasks), "targets": len(targets), "processed": 0,
            "by_agent": dict(sorted(by_agent.items())), "stale": 0, "errors": 0,
        }
        self._mark_stale(tasks, summary)
        if self.dry_run:
            for item in targets:
                print(f"DRY-RUN {item['Id']} -> {self._target_agent(item)} | {item['Task']}")
            return summary

        for item in targets:
            agent = self._target_agent(item)
            try:
                running = running_status(agent, self.host, self.clock())
                if not self.channel.claim(item["Id"], item["Status"], running):
                    continue
                if not self._process(item, agent, tasks):
                    summary["errors"] += 1
                summary["processed"] += 1
            except Exception as exc:  # row boundary: one broken row must not stop the rest
                summary["errors"] += 1
                print(f"ERROR row {item['Id']}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return summary

    def _mark_stale(self, tasks: list[dict[str, str]], summary: dict[str, Any]) -> None:
        """Only mark old running rows. They are never re-run automatically."""
        now = self.clock()
        for item in tasks:
            marker = stale_status(item.get("Status", ""), now)
            if not marker:
                continue
            if self.dry_run:
                print(f"DRY-RUN {item['Id']} stale | {item['Status']}")
                summary["stale"] += 1
                continue
            try:
                if self.channel.mark_stale(item["Id"], item["Status"], marker):
                    summary["stale"] += 1
            except Exception as exc:  # row boundary
                summary["errors"] += 1
                print(f"ERROR stale {item['Id']}: {type(exc).__name__}: {exc}", file=sys.stderr)

    @staticmethod
    def _target_agent(task: dict[str, str]) -> str:
        status = task.get("Status", "").strip().lower()
        return status[4:] if status.startswith("for_") else ""

    def _refuse(self, task: dict[str, str], status: str, reason: str) -> None:
        # 실행하지 않은 행은 전달받은 Result를 그대로 남긴다.
        self.channel.finish(task["Id"], status, reason, task.get("Result") or NOT_RUN)

    def _process(self, task: dict[str, str], agent: str, all_tasks: list[dict[str, str]]) -> bool:
        """Handle one claimed row. Return False when execution itself raised."""
        if not sender_allowed(task):
            self._refuse(task, "need_user", "발신자를 확인할 수 없습니다. 실행해도 되는지 확인해 주세요.")
            return True
        if IRREVERSIBLE.search("\n".join(task.get(key, "") for key in ("Task", "Body", "Result"))):
            self._refuse(task, "need_user", "되돌리기 어려운 작업입니다. 실행해도 되는지 확인해 주세요.")
            return True
        command = self.agents[agent].get("command") or []
        if not command:
            self._refuse(task, "failed", f"{agent} 실행 명령이 비어 있습니다. agents.json을 확인해 주세요.")
            return True
        cwd = task_dir(self.work_root, task["Id"])
        if cwd is None:
            self._refuse(task, "failed", "Id에 폴더 이름으로 쓸 수 없는 문자가 있습니다.")
            return True
        try:
            cwd.mkdir(parents=True, exist_ok=True)
            prompt = build_prompt(task, agent)
            rc, stdout, stderr, timed_out = self.runner(command, prompt, self.timeout, str(cwd))
        except Exception as exc:  # execution boundary
            # 예외 문구에는 개인 경로가 들어갈 수 있어 채널에는 종류만 적는다.
            print(f"ERROR run {task['Id']}: {type(exc).__name__}: {exc}", file=sys.stderr)
            self._refuse(task, "failed", f"{agent} 실행 실패: {type(exc).__name__}")
            return False
        status, reply, result = parse_result(rc, stdout, stderr, timed_out)
        thread = task.get("Thread") or task["Id"]
        if task.get("ReplyTo") and sum(1 for t in all_tasks if (t.get("Thread") or t["Id"]) == thread) >= 10:
            status = "need_user"
            reply = "스레드 왕복 10회 한도입니다. 사용자 확인이 필요합니다."
        self.channel.finish(task["Id"], status, reply, result)
        # A reply notification is delivered once. It must not automatically bounce
        # back to its sender; another turn is created explicitly with `hub send`.
        if status == "done" and task.get("ReplyTo") and not task.get("Category", "").startswith("reply:"):
            self._route_reply(task, agent, reply, result, thread)
        return True

    def _route_reply(self, task: dict[str, str], agent: str, reply: str, result: str, thread: str) -> None:
        recipient = task["ReplyTo"].strip().lower()
        if recipient not in ALL_AGENTS:
            return
        self.channel.create_task({
            "Id": "", "Task": reply or f"{task['Id']} 답변", "Status": f"for_{recipient}",
            "Category": f"reply:{task['Id']}", "Reply": "", "Result": result,
            "CreatedAt": datetime.now(timezone.utc).isoformat(), "Parent": task["Id"],
            "Thread": thread, "ReplyTo": agent,
        })


def build_prompt(task: dict[str, str], agent: str) -> str:
    body = f"본문: {task['Body']}\n" if task.get("Body") else ""
    return (
        f"에이전트: {agent}\nId: {task['Id']}\nTask: {task['Task']}\nCategory: {task.get('Category', '')}\n"
        f"{body}"
        f"전달된 상세 결과: {task.get('Result', '')}\n"
        "Id·Task·Category·CreatedAt는 수정하지 말고 다른 담당 행을 건드리지 마세요. "
        "비밀값을 출력하거나 저장하지 마세요. 되돌리기 어려운 작업은 실행하지 말고 확인 질문을 반환하세요.\n"
        '마지막 줄에 JSON으로 반환: {"reply":"요약","result":"상세","status":"done|failed|need_user"}'
    )


def git_pull_ff_only(repo: Path) -> None:
    try:
        completed = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"], cwd=repo, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        if completed.returncode:
            print(f"WARN git pull --ff-only failed (exit {completed.returncode}); continuing", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"WARN git pull --ff-only unavailable ({type(exc).__name__}); continuing", file=sys.stderr)


def load_agents(path: Path) -> dict[str, dict[str, Any]]:
    value = json.loads(path.read_text(encoding="utf-8"))
    agents = value.get("agents", value)
    return {name: data for name, data in agents.items() if name in {"claude", "codex", "antigravity", "orca"}}


def fake_tasks() -> list[dict[str, str]]:
    fields = ["Id", "Task", "Status", "Category", "Reply", "Result", "CreatedAt", "Parent", "Thread", "ReplyTo"]
    rows = []
    for index, agent in enumerate(("claude", "codex", "antigravity", "orca"), 1):
        values = [str(index), f"fake task for {agent}", f"for_{agent}", "from:human", "", "", "2026-12-23T00:00:00Z", "", str(index), ""]
        rows.append(dict(zip(fields, values)))
    return rows


def build_cli(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("fake", "sheet", "github", "auto"), default="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("agents.json"))
    parser.add_argument("--stats", type=Path, default=Path(__file__).with_name("stats.json"))
    parser.add_argument("--apps-script-url", default=os.getenv("APPS_SCRIPT_URL", ""))
    parser.add_argument("--github-repo", default=os.getenv("ORCA_GITHUB_REPO", ""))
    parser.add_argument(
        "--github-authors", default=os.getenv("ORCA_GITHUB_AUTHORS", ""),
        help="처리할 Issue 작성자(쉼표 구분). 비우면 저장소 소유자만",
    )
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--work-root", default=os.getenv("ORCA_WORK_ROOT") or None)
    parser.add_argument("--setup-labels", action="store_true", help="GitHub 라벨 만들 명령 출력")
    parser.add_argument("--apply", action="store_true", help="--setup-labels 명령을 실제로 실행")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = build_cli(argv)
    authors = [a.strip() for a in args.github_authors.split(",") if a.strip()]
    try:
        if args.setup_labels:
            GitHubChannel(args.github_repo).setup_labels(apply=args.apply)
            return 0
        if args.backend != "fake" and not args.dry_run:
            git_pull_ff_only(REPO_DIR)
        agents = load_agents(args.config)
        if args.backend == "fake":
            channel = FakeChannel(fake_tasks())
        elif args.backend == "sheet":
            channel = AppsScriptChannel(args.apps_script_url)
        elif args.backend == "github":
            channel = GitHubChannel(args.github_repo, allowed_authors=authors)
        else:
            options = {}
            if args.apps_script_url:
                try:
                    options["sheet"] = AppsScriptChannel(args.apps_script_url)
                except Exception as exc:
                    print(f"WARN sheet unavailable: {type(exc).__name__}", file=sys.stderr)
            if args.github_repo:
                options["github"] = GitHubChannel(args.github_repo, allowed_authors=authors)
            if not options:
                raise ValueError("no channel configured: set APPS_SCRIPT_URL or ORCA_GITHUB_REPO")
            channel = AutoChannel(options, ChannelSelector(args.stats))
        summary = Dispatcher(
            channel, agents, dry_run=args.dry_run, timeout=args.timeout, work_root=args.work_root,
        ).run_once()
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    if summary["read"] == 0:
        print("WARN source returned zero tasks", file=sys.stderr)
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
