#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orca_sheet_worker.py — 멀티 에이전트 Google Sheets 작업함(Tasks 탭) 감시 워커

사용자의 구글 시트(작업함) Tasks 탭을 주기적으로 확인해서
"내 담당"(Status = for_<agent>)인 행만 집어가 running:<agent> → done/failed 로 처리한다.

지원 백엔드 (--backend auto|apps_script|gog|gspread)
  - apps_script : 시트에 붙인 Apps Script 웹앱(/exec) + 토큰  (README의 Code.gs 참고)
  - gog         : gog CLI (이미 gog 로그인이 되어 있는 환경)
  - gspread     : Google Sheets API (서비스 계정 JSON 또는 OAuth)

사용 예
  python3 orca_sheet_worker.py --agent claude --once
  python3 orca_sheet_worker.py --agent claude --interval 60
  python3 orca_sheet_worker.py --agent codex  --interval 60 --cmd "codex exec {prompt}"
  python3 orca_sheet_worker.py --agent claude --once --dry-run

자세한 설정·프롬프트 예시는 같은 폴더의 orca_worker_README.md 를 본다.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

# 실제 ID·URL은 코드에 두지 않는다. 환경변수나 인자로 준다.
DEFAULT_SHEET_ID = ""
DEFAULT_APPS_SCRIPT_URL = ""

TASKS_SHEET = "Tasks"
TASKS_RANGE = "A1:G500"
HEADER = ["Id", "Task", "Status", "Category", "Reply", "Result", "CreatedAt"]
COL = {name: i for i, name in enumerate(HEADER)}
COL_LETTER = {name: chr(ord("A") + i) for i, name in enumerate(HEADER)}
# 절대 건드리면 안 되는 컬럼: Id(A), Task(B), Category(D), CreatedAt(G)
# 워커가 쓰는 컬럼: Status(C), Reply(E), Result(F)

AGENTS = ("claude", "codex", "antigravity", "muse", "orca", "pickle")
RUNNING_PREFIX = "running:"

# 기본 실행 명령 템플릿 (필요한 곳만 기본값 제공, 나머지는 ORCA_CMD_<AGENT> 로 지정)
DEFAULT_COMMANDS = {
    "claude": "claude -p {prompt}",
    "codex": "codex exec {prompt}",
}

PLACEHOLDER_RE = re.compile(r"\{(prompt|task|id|category|row|agent)\}")


class SheetError(Exception):
    """시트 연결/읽기/쓰기 오류."""


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------

def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def _parse_json_object(text: str) -> Any:
    """텍스트 어딘가에 섞여 있어도 JSON 객체를 읽어낸다."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start:end + 1])
    raise json.JSONDecodeError("JSON object not found", text, 0)


def normalize_rows(values: Sequence[Sequence[Any]]) -> List[List[str]]:
    """A~G 7컬럼 고정 길이의 문자열 행 리스트로 맞춘다."""
    rows: List[List[str]] = []
    for raw in values or []:
        cells = ["" if c is None else str(c) for c in raw]
        if len(cells) < len(HEADER):
            cells += [""] * (len(HEADER) - len(cells))
        rows.append(cells[: len(HEADER)])
    return rows


def clip(text: str, limit: int) -> str:
    text = text or ""
    if limit and len(text) > limit:
        suffix = f"\n…(생략, 원문 {len(text):,}자)"
        return text[: max(0, limit - len(suffix))] + suffix
    return text


def claimable_statuses(agent: str, include_orca: bool) -> set:
    """이 에이전트가 집어갈 수 있는 Status 값 집합."""
    statuses = {f"for_{agent}"}
    if agent == "pickle":
        statuses.add("pending")
    if agent == "orca":
        statuses.add("for_orca")
    elif include_orca:
        statuses.add("for_orca")
    return statuses


# ---------------------------------------------------------------------------
# 백엔드
# ---------------------------------------------------------------------------

class BaseBackend:
    name = "base"

    def read_tasks(self) -> List[List[str]]:
        raise NotImplementedError

    def write_cells(self, range_a1: str, values: List[List[str]]) -> None:
        raise NotImplementedError

    def write_many(self, updates: List[Tuple[str, List[List[str]]]]) -> None:
        for range_a1, values in updates:
            self.write_cells(range_a1, values)

    def claim(self, row: int, agent: str, allowed: set) -> bool:
        """행을 집는다. 성공하면 Status 를 running:<agent> 로 바꾸고 True."""
        status = self.read_row_status(row)
        if status.strip().lower() not in allowed:
            return False
        self.write_cells(
            f"{TASKS_SHEET}!{COL_LETTER['Status']}{row}",
            [[f"{RUNNING_PREFIX}{agent}"]],
        )
        return True

    def read_row_status(self, row: int) -> str:
        rows = self.read_tasks()
        idx = row - 1
        if 0 <= idx < len(rows):
            return rows[idx][COL["Status"]]
        return ""


class GogBackend(BaseBackend):
    """gog CLI 기반 (이미 `gog` 로그인이 되어 있는 환경에서 추가 설치 없이 사용)."""

    name = "gog"

    def __init__(self, sheet_id: str):
        self.sheet_id = sheet_id
        self.gog = shutil.which("gog") or "gog"

    def _run_gog(self, args: List[str], timeout: int = 120) -> Dict[str, Any]:
        try:
            proc = subprocess.run(
                [self.gog] + args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise SheetError("gog CLI를 찾을 수 없습니다. `gog`를 설치/로그인하거나 다른 백엔드를 쓰세요.") from exc
        except subprocess.TimeoutExpired as exc:
            raise SheetError("gog 호출이 시간 초과됐습니다.") from exc
        out = (proc.stdout or "").strip()
        if not out:
            raise SheetError(
                f"gog 출력이 비어 있습니다 (exit={proc.returncode}): {(proc.stderr or '').strip()[:300]}"
            )
        try:
            env = _parse_json_object(out)
        except json.JSONDecodeError as exc:
            raise SheetError(f"gog 응답을 JSON으로 읽지 못했습니다: {out[:200]!r}") from exc
        if not isinstance(env, dict) or not env.get("ok"):
            msg = env.get("message") if isinstance(env, dict) else str(env)[:300]
            raise SheetError(f"gog 오류: {msg}")
        return env

    def read_tasks(self) -> List[List[str]]:
        env = self._run_gog(
            ["--readonly", "sheets", "get", self.sheet_id, f"{TASKS_SHEET}!{TASKS_RANGE}"]
        )
        values = (env.get("data") or {}).get("values") or []
        return normalize_rows(values)

    def write_cells(self, range_a1: str, values: List[List[str]]) -> None:
        values_json = json.dumps(values, ensure_ascii=False)
        self._run_gog(
            [
                "sheets",
                "update",
                self.sheet_id,
                range_a1,
                "--input",
                "RAW",
                "--values-json",
                values_json,
            ]
        )


class GspreadBackend(BaseBackend):
    """Google Sheets API(gspread) 기반. 서비스 계정 JSON 또는 OAuth 사용."""

    name = "gspread"

    def __init__(self, sheet_id: str):
        try:
            import gspread  # type: ignore
        except ImportError as exc:
            raise SheetError(
                "gspread 패키지가 없습니다. `pip install gspread` 후 다시 실행하세요."
            ) from exc
        creds = os.getenv("GSPREAD_CREDENTIALS") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if creds:
            gc = gspread.service_account(filename=creds)
        else:
            gc = gspread.oauth()
        self.ss = gc.open_by_key(sheet_id)
        self.ws = self.ss.worksheet(TASKS_SHEET)

    def read_tasks(self) -> List[List[str]]:
        values = self.ws.get(TASKS_RANGE)
        return normalize_rows(values)

    def write_cells(self, range_a1: str, values: List[List[str]]) -> None:
        rng = range_a1.split("!", 1)[1] if "!" in range_a1 else range_a1
        try:
            self.ws.update(rng, values, raw=True)
        except TypeError:
            try:
                self.ws.update(rng, values, value_input_option="RAW")
            except TypeError:
                self.ws.update(rng, values)


class AppsScriptBackend(BaseBackend):
    """Apps Script 웹앱(/exec) + 토큰 기반. README 의 Code.gs 가 이 규약을 구현한다."""

    name = "apps_script"

    def __init__(self, url: str, token: str):
        if not url:
            raise SheetError("APPS_SCRIPT_URL 이 비어 있습니다.")
        self.url = url
        self.token = token or ""

    def _call(self, payload: Dict[str, Any], timeout: int = 60) -> Dict[str, Any]:
        body = dict(payload)
        body["token"] = self.token
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            raise SheetError(f"Apps Script 호출 실패 HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SheetError(f"Apps Script 연결 실패: {exc}") from exc
        try:
            obj = _parse_json_object(raw)
        except json.JSONDecodeError as exc:
            raise SheetError(f"Apps Script 응답이 JSON이 아닙니다: {raw[:200]!r}") from exc
        if not isinstance(obj, dict) or not obj.get("ok"):
            err = obj.get("error") if isinstance(obj, dict) else raw[:200]
            if str(err).strip().lower() == "unauthorized":
                raise SheetError(
                    "Apps Script가 unauthorized 를 반환했습니다. "
                    "APPS_SCRIPT_TOKEN 과 Code.gs 의 TOKEN 값이 같은지 확인하세요."
                )
            raise SheetError(f"Apps Script 오류: {err}")
        return obj

    def read_tasks(self) -> List[List[str]]:
        obj = self._call({"action": "list", "sheet": TASKS_SHEET, "range": TASKS_RANGE})
        values = obj.get("values") or obj.get("rows") or []
        return normalize_rows(values)

    def write_cells(self, range_a1: str, values: List[List[str]]) -> None:
        self._call({"action": "update", "updates": [{"range": range_a1, "values": values}]})

    def write_many(self, updates: List[Tuple[str, List[List[str]]]]) -> None:
        payload_updates = [{"range": r, "values": v} for r, v in updates]
        self._call({"action": "update", "updates": payload_updates})

    def claim(self, row: int, agent: str, allowed: set) -> bool:
        obj = self._call(
            {
                "action": "claim",
                "sheet": TASKS_SHEET,
                "row": row,
                "agent": agent,
                "expect": sorted(allowed),
            }
        )
        return bool(obj.get("claimed"))


def make_backend(args: argparse.Namespace) -> BaseBackend:
    backend = args.backend
    if backend == "auto":
        if os.getenv("APPS_SCRIPT_URL") or os.getenv("ORCA_APPS_SCRIPT_URL"):
            backend = "apps_script"
        elif os.getenv("APPS_SCRIPT_TOKEN") or os.getenv("ORCA_APPS_SCRIPT_TOKEN"):
            backend = "apps_script"
        elif shutil.which("gog"):
            backend = "gog"
        elif importlib.util.find_spec("gspread"):
            backend = "gspread"
        else:
            raise SheetError(
                "사용할 수 있는 시트 연결 방식이 없습니다. README 를 보고 셋 중 하나를 설정하세요: "
                "(1) APPS_SCRIPT_URL + APPS_SCRIPT_TOKEN, (2) gog CLI 로그인, (3) pip install gspread + 자격증명."
            )
    if backend == "apps_script":
        return AppsScriptBackend(args.apps_script_url, args.apps_script_token)
    if backend in ("gog", "gspread") and not args.sheet_id:
        raise SheetError("SHEET_ID 가 비어 있습니다. 환경변수 SHEET_ID 또는 --sheet-id 로 지정하세요.")
    if backend == "gog":
        return GogBackend(args.sheet_id)
    if backend == "gspread":
        return GspreadBackend(args.sheet_id)
    raise SheetError(f"알 수 없는 백엔드: {backend}")


# ---------------------------------------------------------------------------
# 에이전트 실행
# ---------------------------------------------------------------------------

def resolve_command_template(agent: str, cli_cmd: Optional[str]) -> str:
    if cli_cmd:
        return cli_cmd.strip()
    env_val = os.getenv(f"ORCA_CMD_{agent.upper()}")
    if env_val and env_val.strip():
        return env_val.strip()
    env_val = os.getenv("ORCA_CMD")
    if env_val and env_val.strip():
        return env_val.strip()
    return DEFAULT_COMMANDS.get(agent, "")


def build_prompt(agent: str, row: int, rec: Dict[str, str]) -> str:
    return (
        f"당신은 구글 시트 공동 작업함의 '{agent}' 에이전트입니다. 아래 작업 1건만 처리하세요.\n\n"
        "[작업 정보]\n"
        f"- 시트 행: {row}\n"
        f"- Id: {rec.get('Id') or '(없음)'}\n"
        f"- Category(보낸 곳): {rec.get('Category') or '(없음)'}\n"
        f"- CreatedAt: {rec.get('CreatedAt') or '(없음)'}\n"
        f"- Task: {rec.get('Task', '')}\n\n"
        "[지켜야 할 규칙]\n"
        "1. 이 작업만 처리하고, 시트의 Id · Task · Category · CreatedAt 컬럼은 절대 수정하지 마세요.\n"
        "2. 외부 발송(메일·메시지·SNS), 결제, 삭제, 예약 확정 등 되돌리기 어려운 작업은 절대 임의로 실행하지 말고 "
        'status="failed", reply에 사용자에게 할 확인 질문을 적으세요.\n'
        "3. 타인 소유의 Google Drive 공유폴더는 절대 수정·삭제·업로드하지 말고, "
        "읽기와 개인 공간 사본 저장만 허용하세요.\n"
        "4. 결과에 링크가 있으면 원문 URL을 그대로 적으세요.\n"
        "5. 완료하면 status=\"done\", 할 수 없거나 확인이 필요하면 status=\"failed\".\n\n"
        "[출력 형식] 최종 출력의 맨 마지막 줄에 아래 형식의 JSON 객체 한 줄을 출력하세요.\n"
        '{"reply": "한두 문장 요약", "result": "자세한 결과와 링크", "status": "done"}\n'
    )


def render_argv(template: str, values: Dict[str, str]) -> List[str]:
    tokens = shlex.split(template, posix=True)
    if not tokens:
        raise SheetError("실행 명령 템플릿이 비어 있습니다.")

    def repl(match: "re.Match[str]") -> str:
        return values.get(match.group(1), match.group(0))

    return [PLACEHOLDER_RE.sub(repl, tok) for tok in tokens]


def execute_command(
    template: str,
    prompt: str,
    extra_values: Dict[str, str],
    timeout: int,
    cwd: Optional[str],
) -> Tuple[int, str, str, bool]:
    """명령을 실행하고 (returncode, stdout, stderr, timed_out) 를 돌려준다."""
    values = dict(extra_values)
    values["prompt"] = prompt
    argv = render_argv(template, values)

    exe = argv[0]
    if not os.path.isabs(exe) and os.path.exists(exe):
        exe = os.path.abspath(exe)
    else:
        found = shutil.which(exe)
        if found:
            exe = found
    argv[0] = exe
    use_shell = os.name == "nt" and exe.lower().endswith((".cmd", ".bat"))

    env = dict(os.environ)
    env["ORCA_AGENT"] = values.get("agent", "")
    env["ORCA_ROW"] = values.get("row", "")

    try:
        proc = subprocess.run(
            argv,
            cwd=cwd or None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            shell=use_shell,
        )
        return proc.returncode, (proc.stdout or ""), (proc.stderr or ""), False
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return -1, out, err + f"\n(시간 초과 {timeout}초)", True
    except FileNotFoundError as exc:
        return 127, "", f"실행 명령을 찾을 수 없습니다: {argv[0]} ({exc})", False
    except OSError as exc:
        return 126, "", f"실행 명령을 시작하지 못했습니다: {exc}", False


def _extract_final_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and any(k in obj for k in ("reply", "result", "status")):
            return obj
    except json.JSONDecodeError:
        pass

    for block in reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict) and any(k in obj for k in ("reply", "result", "status")):
                return obj
        except json.JSONDecodeError:
            continue

    positions = [m.start() for m in re.finditer(r"\{", text)]
    for pos in reversed(positions[-200:]):
        candidate = text[pos:].strip()
        end = candidate.rfind("}")
        if end == -1:
            continue
        try:
            obj = json.loads(candidate[: end + 1])
            if isinstance(obj, dict) and any(k in obj for k in ("reply", "result", "status")):
                return obj
        except json.JSONDecodeError:
            continue

    for line in reversed(text.splitlines()):
        s = line.strip().strip("`").strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and any(k in obj for k in ("reply", "result", "status")):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def parse_result(
    returncode: int,
    stdout: str,
    stderr: str,
    timed_out: bool,
    max_reply: int,
    max_result: int,
) -> Tuple[str, str, str]:
    """(status, reply, result) 를 만든다. status 는 done 또는 failed."""
    out = (stdout or "").strip()
    err = (stderr or "").strip()
    parsed = _extract_final_json(out)

    reply = ""
    result = ""
    status = ""

    if isinstance(parsed, dict):
        reply = str(parsed.get("reply", "") or "").strip()
        result = str(parsed.get("result", "") or "").strip()
        st = str(parsed.get("status", "") or "").strip().lower()
        if st in ("done", "failed"):
            status = st

    if not status:
        status = "done" if (returncode == 0 and not timed_out) else "failed"
    if returncode != 0 or timed_out:
        status = "failed"

    if not reply:
        first_line = ""
        for line in out.splitlines():
            if line.strip():
                first_line = line.strip().lstrip("#").strip()
                break
        if timed_out:
            reply = "실행 시간 초과로 실패했습니다."
        elif returncode != 0:
            reply = (
                f"실행 실패(exit {returncode}): {first_line}"
                if first_line
                else f"실행 실패(exit {returncode})"
            )
        else:
            reply = first_line[:300] if first_line else "완료 (출력 없음)"

    if not result:
        if returncode != 0 or timed_out:
            parts = []
            if out:
                parts.append(out)
            if err:
                parts.append("[stderr]\n" + err)
            result = "\n".join(parts) if parts else f"실행 실패 (exit {returncode})"
        else:
            result = out or "완료 — 출력이 비어 있습니다."

    return status, clip(reply, max_reply), clip(result, max_result)


# ---------------------------------------------------------------------------
# 워커
# ---------------------------------------------------------------------------

class Worker:
    def __init__(
        self,
        backend: BaseBackend,
        agent: str,
        cmd_template: str,
        timeout: int,
        cwd: Optional[str],
        include_orca: bool,
        dry_run: bool,
        max_rows: int,
        max_reply: int,
        max_result: int,
    ):
        self.backend = backend
        self.agent = agent
        self.cmd_template = cmd_template
        self.timeout = timeout
        self.cwd = cwd
        self.include_orca = include_orca
        self.dry_run = dry_run
        self.max_rows = max_rows
        self.max_reply = max_reply
        self.max_result = max_result

    def allowed_statuses(self) -> set:
        return claimable_statuses(self.agent, self.include_orca)

    def process_once(self) -> int:
        rows = self.backend.read_tasks()
        if not rows:
            log("Tasks 탭이 비어 있거나 읽을 내용이 없습니다.")
            return 0

        header = [h.strip() for h in rows[0]]
        if header[: len(HEADER)] != HEADER:
            log(f"경고: Tasks!A1:G1 헤더가 규약과 다릅니다: {header[: len(HEADER)]} (규약: {HEADER})")
            if not any(h in header for h in ("Task", "Status")):
                log("Tasks 헤더에 Task/Status 가 없어 중단합니다.")
                return 0

        allowed = self.allowed_statuses()
        targets: List[Tuple[int, Dict[str, str]]] = []
        for row_num, cells in enumerate(rows[1:], start=2):
            rec = {name: cells[COL[name]] for name in HEADER}
            status = rec["Status"].strip().lower()
            if rec["Task"].strip() and status in allowed:
                targets.append((row_num, rec))

        if not targets:
            log(f"[{self.agent}] 내 담당 행 없음 (찾는 Status: {', '.join(sorted(allowed))})")
            return 0

        if self.max_rows and self.max_rows > 0:
            targets = targets[: self.max_rows]

        if self.dry_run:
            log(f"[{self.agent}] (dry-run) 처리 대상 {len(targets)}건 — 시트는 바꾸지 않습니다.")
            for row_num, rec in targets:
                log(
                    f"  행 {row_num} | Status={rec['Status']} | Category={rec['Category']} | "
                    f"Task={rec['Task'][:80]}"
                )
            return 0

        processed = 0
        for row_num, rec in targets:
            try:
                if self.claim_and_run(row_num, rec):
                    processed += 1
            except SheetError as exc:
                log(f"행 {row_num} 처리 중 시트 오류: {exc}")
            except Exception as exc:  # noqa: BLE001
                log(f"행 {row_num} 처리 중 예기치 못한 오류: {exc!r}")
                traceback.print_exc()
        return processed

    def claim_and_run(self, row_num: int, rec: Dict[str, str]) -> bool:
        allowed = self.allowed_statuses()
        claimed = self.backend.claim(row_num, self.agent, allowed)
        if not claimed:
            log(f"행 {row_num}: 상태가 이미 바뀌어 건너뜁니다.")
            return False

        task_preview = rec["Task"].strip().replace("\n", " ")[:80]
        log(f"행 {row_num} 집음 → {RUNNING_PREFIX}{self.agent}: {task_preview}")
        started = time.time()

        extra = {
            "task": rec["Task"],
            "id": rec["Id"],
            "category": rec["Category"],
            "row": str(row_num),
            "agent": self.agent,
        }
        prompt = build_prompt(self.agent, row_num, rec)

        try:
            rc, out, err, timed_out = execute_command(
                self.cmd_template, prompt, extra, self.timeout, self.cwd
            )
            status, reply, result = parse_result(
                rc, out, err, timed_out, self.max_reply, self.max_result
            )
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            reply = f"워커 실행 오류: {exc}"
            result = traceback.format_exc()

        elapsed = time.time() - started
        self.finish_row(row_num, status, reply, result)
        log(f"행 {row_num} → {status} ({elapsed:.1f}초): {reply[:80]}")
        return True

    def finish_row(self, row_num: int, status: str, reply: str, result: str) -> None:
        e_range = (
            f"{TASKS_SHEET}!{COL_LETTER['Reply']}{row_num}:{COL_LETTER['Result']}{row_num}"
        )
        c_range = f"{TASKS_SHEET}!{COL_LETTER['Status']}{row_num}"
        # Reply·Result 를 먼저 쓰고 Status(C열)를 마지막에 바꾼다.
        self.backend.write_many([(e_range, [[reply, result]]), (c_range, [[status]])])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orca_sheet_worker.py",
        description=(
            "멀티 에이전트 Google Sheets 작업함(Tasks 탭) 감시 워커. "
            "내 담당(Status=for_<agent>) 행만 집어 running:<agent> → done/failed 로 처리한다."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "예시:\n"
            "  python3 orca_sheet_worker.py --agent claude --once\n"
            "  python3 orca_sheet_worker.py --agent claude --interval 60\n"
            "  python3 orca_sheet_worker.py --agent codex --interval 60 --cmd \"codex exec {prompt}\"\n"
            "  python3 orca_sheet_worker.py --agent claude --once --dry-run\n\n"
            "환경변수: SHEET_ID, AGENT_NAME, APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN, "
            "ORCA_BACKEND, ORCA_CMD_<AGENT>(예: ORCA_CMD_CLAUDE), ORCA_INTERVAL, ORCA_TIMEOUT, ORCA_WORKDIR"
        ),
    )
    parser.add_argument("--agent", choices=AGENTS, default=None, help="이 워커가 대신할 에이전트")
    parser.add_argument("--once", action="store_true", help="한 번만 확인해 처리하고 종료")
    parser.add_argument(
        "--interval",
        type=float,
        default=float(os.getenv("ORCA_INTERVAL", "60")),
        help="반복 감시 간격(초). 기본 60",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "apps_script", "gog", "gspread"),
        default=os.getenv("ORCA_BACKEND", "auto"),
        help="시트 연결 방식. 기본 auto",
    )
    parser.add_argument(
        "--sheet-id",
        default=os.getenv("SHEET_ID") or os.getenv("ORCA_SHEET_ID") or DEFAULT_SHEET_ID,
        help="스프레드시트 ID",
    )
    parser.add_argument(
        "--cmd",
        default=None,
        help="실행 명령 템플릿. 예: \"claude -p {prompt}\" ({prompt}, {task}, {id}, {row}, {category}, {agent} 사용 가능)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=int(os.getenv("ORCA_TIMEOUT", "600")),
        help="에이전트 명령 1건당 제한 시간(초). 기본 600",
    )
    parser.add_argument(
        "--cwd",
        default=os.getenv("ORCA_WORKDIR") or None,
        help="에이전트 명령을 실행할 작업 폴더",
    )
    parser.add_argument(
        "--include-orca",
        action="store_true",
        default=str(os.getenv("ORCA_INCLUDE_FOR_ORCA", "0")).lower() in ("1", "true", "yes", "y"),
        help="for_orca(오르카 공통) 행도 함께 집어간다",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="처리 대상만 보여주고 시트는 바꾸지 않는다",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=0,
        help="한 번에 처리할 최대 행 수 (0 = 제한 없음)",
    )
    parser.add_argument(
        "--max-result-chars",
        type=int,
        default=int(os.getenv("ORCA_MAX_RESULT_CHARS", "12000")),
        help="Result 컬럼에 쓸 최대 글자 수. 기본 12000",
    )
    parser.add_argument(
        "--apps-script-url",
        default=os.getenv("APPS_SCRIPT_URL") or os.getenv("ORCA_APPS_SCRIPT_URL") or DEFAULT_APPS_SCRIPT_URL,
        help="Apps Script 웹앱 /exec URL",
    )
    parser.add_argument(
        "--apps-script-token",
        default=os.getenv("APPS_SCRIPT_TOKEN") or os.getenv("ORCA_APPS_SCRIPT_TOKEN") or "",
        help="Apps Script 웹앱 토큰 (Code.gs 의 TOKEN 값)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.agent:
        env_agent = (os.getenv("AGENT_NAME") or "").strip().lower()
        if env_agent:
            if env_agent not in AGENTS:
                parser.error(f"AGENT_NAME={env_agent!r} 은(는) 지원하지 않습니다. 선택지: {', '.join(AGENTS)}")
            args.agent = env_agent
        else:
            parser.error(f"--agent 를 지정하세요 (또는 AGENT_NAME 환경변수). 선택지: {', '.join(AGENTS)}")
    if args.interval <= 0:
        parser.error("--interval 은 0보다 커야 합니다.")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    agent = args.agent

    try:
        backend = make_backend(args)
    except SheetError as exc:
        log(f"시트 연결 준비 실패: {exc}")
        return 2

    cmd_template = resolve_command_template(agent, args.cmd)
    if not cmd_template and not args.dry_run:
        log(
            f"[{agent}] 실행 명령이 설정되지 않았습니다. "
            f"--cmd \"...\" 또는 환경변수 ORCA_CMD_{agent.upper()} 를 지정하세요. "
            "(예: --cmd \"claude -p {prompt}\")"
        )
        return 2

    worker = Worker(
        backend=backend,
        agent=agent,
        cmd_template=cmd_template,
        timeout=args.timeout,
        cwd=args.cwd,
        include_orca=bool(args.include_orca),
        dry_run=args.dry_run,
        max_rows=args.max_rows,
        max_reply=500,
        max_result=args.max_result_chars,
    )

    log(
        f"워커 시작: agent={agent}, backend={backend.name}, "
        f"mode={'once' if args.once else f'loop {args.interval:g}s'}, "
        f"statuses={', '.join(sorted(worker.allowed_statuses()))}"
    )

    if args.once:
        try:
            done = worker.process_once()
            return 0 if done >= 0 else 1
        except SheetError as exc:
            log(f"시트 오류: {exc}")
            return 1

    try:
        while True:
            try:
                worker.process_once()
            except SheetError as exc:
                log(f"시트 오류: {exc}")
            except Exception as exc:  # noqa: BLE001
                log(f"예기치 못한 오류: {exc!r}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log("중단(Ctrl+C).")
        return 0


if __name__ == "__main__":
    sys.exit(main())
