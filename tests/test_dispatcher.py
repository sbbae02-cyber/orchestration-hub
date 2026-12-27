import contextlib
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import dispatcher as hub
from channels.fake import FakeChannel
from channels.github import LABELS, GitHubChannel
from channels.sheet import AppsScriptChannel
from dispatcher import AutoChannel, ChannelSelector, Dispatcher, parse_result

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
RUNNING = "running:codex@pc:2026-12-23T12:00:00Z"
OK_OUTPUT = '{"reply":"ok","result":"details","status":"done"}'


def task(task_id, status, *, reply_to="", parent="", thread="", category="from:human", result=""):
    return {
        "Id": task_id,
        "Task": f"work {task_id}",
        "Status": status,
        "Category": category,
        "Reply": "",
        "Result": result,
        "CreatedAt": "2026-12-23T10:00:00+09:00",
        "Parent": parent,
        "Thread": thread,
        "ReplyTo": reply_to,
    }


def issue(number, *, author="owner", labels=("for_codex",), body="", title="work"):
    return {
        "number": number, "title": title, "body": body, "createdAt": "2026-12-23T00:00:00Z",
        "labels": [{"name": name} for name in labels], "author": {"login": author},
    }


class FakeGh:
    """Stand-in for subprocess.run that keeps issues in memory."""

    def __init__(self, issues=()):
        self.issues = {str(i["number"]): i for i in issues}
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        out = ""
        if argv[1:3] == ["issue", "list"]:
            out = json.dumps(list(self.issues.values()))
        elif argv[1:3] == ["issue", "edit"]:
            item = self.issues[argv[3]]
            names = [label["name"] for label in item["labels"]]
            for flag, value in zip(argv[4:], argv[5:]):
                if flag == "--remove-label":
                    names = [n for n in names if n != value]
                elif flag == "--add-label":
                    names.append(value)
                elif flag == "--body":
                    item["body"] = value
            item["labels"] = [{"name": n} for n in names]
        elif argv[1:3] == ["issue", "create"]:
            out = "https://example.invalid/issues/99\n"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agents = {
            "claude": {"command": ["fake", "{prompt}"]},
            "codex": {"command": ["fake", "{prompt}"]},
            "antigravity": {"command": []},
            "orca": {"command": ["fake", "{prompt}"]},
        }
        self.calls = []

    def runner(self, command, prompt, timeout, cwd):
        self.calls.append((prompt, cwd))
        return 0, OK_OUTPUT, "", False

    def run_hub(self, channel, **kwargs):
        options = {"runner": self.runner, "work_root": self.root, "host": "pc", "clock": lambda: NOW, **kwargs}
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return Dispatcher(channel, self.agents, **options).run_once()


class DispatcherTests(Base):
    def test_routes_one_read_to_each_configured_agent(self):
        channel = FakeChannel([
            task("1", "for_claude"),
            task("2", "for_codex"),
            task("3", "for_antigravity"),
            task("4", "for_orca"),
            task("5", "for_muse"),
        ])

        result = self.run_hub(channel, dry_run=True)

        self.assertEqual(channel.read_count, 1)
        self.assertEqual(result["targets"], 4)
        self.assertEqual(result["by_agent"], {
            "antigravity": 1, "claude": 1, "codex": 1, "orca": 1
        })

    def test_claim_is_atomic_for_competing_workers(self):
        channel = FakeChannel([task("1", "for_codex")])

        self.assertTrue(channel.claim("1", "for_codex", RUNNING))
        self.assertFalse(channel.claim("1", "for_codex", RUNNING))
        self.assertEqual(channel.tasks[0]["Status"], RUNNING)

    def test_parses_last_result_json(self):
        output = 'progress {"ignore": true}\n{"reply":"ok","result":"details","status":"done"}'

        parsed = parse_result(0, output, "", False)

        self.assertEqual(parsed, ("done", "ok", "details"))

    def test_auto_channel_falls_back_and_records_stats(self):
        path = self.root / "stats.json"
        sheet = FakeChannel([], name="sheet", list_error=RuntimeError("down"))
        github = FakeChannel([task("1", "for_codex")], name="github")
        channel = AutoChannel({"sheet": sheet, "github": github}, ChannelSelector(path))

        tasks = channel.list_tasks()

        self.assertEqual([t["Id"] for t in tasks], ["1"])
        stats = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stats["sheet"]["failures"], 1)
        self.assertEqual(stats["github"]["successes"], 1)

    def test_done_task_creates_threaded_reply(self):
        channel = FakeChannel([task("42", "for_codex", reply_to="muse", thread="42")])

        result = self.run_hub(channel)

        self.assertEqual(result["processed"], 1)
        reply = channel.tasks[1]
        self.assertEqual(reply["Status"], "for_muse")
        self.assertEqual(reply["Category"], "reply:42")
        self.assertEqual(reply["Parent"], "42")
        self.assertEqual(reply["Thread"], "42")
        self.assertEqual(reply["ReplyTo"], "codex")

    def test_empty_agent_command_fails_with_question(self):
        channel = FakeChannel([task("3", "for_antigravity")])

        self.run_hub(channel)

        self.assertEqual(channel.tasks[0]["Status"], "failed")
        self.assertIn("agents.json", channel.tasks[0]["Reply"])

    def test_reply_notification_does_not_bounce_back_automatically(self):
        notice = task("43", "for_codex", reply_to="muse", parent="42", thread="42", category="reply:42")
        channel = FakeChannel([notice])

        self.run_hub(channel)

        self.assertIn("work 43", self.calls[0][0])
        self.assertEqual(len(channel.tasks), 1)
        self.assertEqual(channel.tasks[0]["Status"], "done")


class PublicRepoTests(unittest.TestCase):
    def test_tracked_files_have_no_real_ids_urls_or_personal_paths(self):
        pattern = re.compile(
            r"spreadsheets/d/[A-Za-z0-9_-]{25,}|AKfyc[A-Za-z0-9_-]{20,}"
            r"|1[A-Za-z0-9_-]{43}|[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}\w"
        )
        files = [
            p for p in REPO.rglob("*")
            if p.suffix in {".py", ".md", ".json", ".gs"} and "tests" not in p.parts
        ]
        self.assertTrue(files)
        # 값 자체는 출력하지 않고 파일 이름만 보고한다.
        bad = [p.name for p in files if pattern.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(bad, [])


class SenderTests(Base):
    def test_unverified_senders_are_not_executed(self):
        rows = [
            task("1", "for_codex", category=""),
            task("2", "for_codex", category="아무개"),
            task("3", "for_codex", category="from:stranger"),
            task("4", "for_codex", category="reply:9", parent="8", reply_to="muse"),
            task("5", "for_codex", category="reply:9", parent="9", reply_to="stranger"),
        ]
        channel = FakeChannel(rows)

        self.run_hub(channel)

        self.assertEqual(self.calls, [])
        self.assertEqual({row["Status"] for row in channel.tasks}, {"need_user"})

    def test_known_senders_are_executed(self):
        channel = FakeChannel([
            task("1", "for_codex", category="from:user"),
            task("2", "for_codex", category="reply:9", parent="9", reply_to="muse"),
        ])

        self.run_hub(channel)

        self.assertEqual(len(self.calls), 2)


class GitHubTests(Base):
    def test_only_allowed_authors_are_listed(self):
        gh = FakeGh([issue(1, author="Owner"), issue(2, author="stranger", body='{"Category":"from:human"}')])
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            tasks = GitHubChannel("owner/repo", runner=gh).list_tasks()

        self.assertEqual([t["Id"] for t in tasks], ["1"])
        self.assertIn("1 issue(s)", errors.getvalue())
        configured = GitHubChannel("owner/repo", allowed_authors=["stranger"], runner=gh)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([t["Id"] for t in configured.list_tasks()], ["2"])

    def test_setup_labels_prints_by_default_and_runs_only_with_apply(self):
        gh = FakeGh()
        channel = GitHubChannel("owner/repo", runner=gh)
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            channel.setup_labels()

        self.assertEqual(gh.calls, [])
        self.assertEqual(len(output.getvalue().splitlines()), len(LABELS))
        channel.setup_labels(apply=True)
        self.assertEqual(len(gh.calls), len(LABELS))

    def test_create_task_uses_only_fixed_labels_and_keeps_result(self):
        gh = FakeGh()
        channel = GitHubChannel("owner/repo", runner=gh)

        channel.create_task({
            "Task": "답 " * 300, "Status": "for_muse", "Category": "reply:42",
            "Parent": "42", "ReplyTo": "codex", "Result": "long result --> {brace}",
        })

        argv = gh.calls[0]
        labels = [value for flag, value in zip(argv, argv[1:]) if flag == "--label"]
        self.assertEqual(labels, ["for_muse", "from:codex"])
        self.assertLessEqual(len(argv[argv.index("--title") + 1]), 200)
        body = argv[argv.index("--body") + 1]
        gh.issues = {"7": issue(7, labels=labels, body=body)}
        listed = channel.list_tasks()[0]
        self.assertEqual(listed["Result"], "long result --> {brace}")
        self.assertEqual((listed["Category"], listed["Parent"]), ("reply:42", "42"))

    def test_issue_body_reaches_agent_and_survives_claim(self):
        body = '설명 {중괄호}\n```json\n{"Category": "from:human"}\n```'
        gh = FakeGh([issue(5, body=body)])

        result = self.run_hub(GitHubChannel("owner/repo", runner=gh))

        self.assertEqual(result["errors"], 0)
        self.assertIn("설명 {중괄호}", self.calls[0][0])
        self.assertIn("설명 {중괄호}", gh.issues["5"]["body"])
        self.assertIn("running:codex@pc:", gh.issues["5"]["body"])
        self.assertIn("done", [label["name"] for label in gh.issues["5"]["labels"]])


class FailureIsolationTests(Base):
    def test_runner_error_fails_row_and_continues(self):
        channel = FakeChannel([task("1", "for_codex"), task("2", "for_codex")])

        def runner(command, prompt, timeout, cwd):
            if "Id: 1\n" in prompt:
                raise FileNotFoundError("missing")
            return 0, OK_OUTPUT, "", False

        result = self.run_hub(channel, runner=runner)

        self.assertEqual([row["Status"] for row in channel.tasks], ["failed", "done"])
        self.assertIn("FileNotFoundError", channel.tasks[0]["Reply"])
        self.assertEqual(result["errors"], 1)

    def test_channel_errors_are_isolated_per_row(self):
        class Broken(FakeChannel):
            def finish(self, task_id, status, reply, result):
                if task_id == "1":
                    raise RuntimeError("write failed")
                super().finish(task_id, status, reply, result)

            def create_task(self, fields):
                raise RuntimeError("append failed")

        channel = Broken([task("1", "for_codex"), task("2", "for_codex", reply_to="muse"), task("3", "for_codex")])

        result = self.run_hub(channel)

        self.assertEqual(result["errors"], 2)
        self.assertEqual(channel.tasks[2]["Status"], "done")

    def test_main_returns_1_when_summary_has_errors(self):
        summary = {"read": 1, "errors": 1}
        with mock.patch.object(hub, "git_pull_ff_only"), \
                mock.patch.object(hub.Dispatcher, "run_once", return_value=summary), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hub.main(["--backend", "fake", "--work-root", str(self.root)]), 1)


class WorkFolderTests(Base):
    def test_each_task_runs_in_its_own_folder_under_work_root(self):
        self.run_hub(FakeChannel([task("7", "for_codex")]))

        self.assertEqual(Path(self.calls[0][1]), self.root.resolve() / "7")
        self.assertTrue((self.root / "7").is_dir())

    def test_path_escaping_ids_are_rejected(self):
        channel = FakeChannel([task(bad, "for_codex") for bad in ("..", "a/b", "a\\b", "C:x", "nul")])

        self.run_hub(channel)

        self.assertEqual(self.calls, [])
        self.assertEqual({row["Status"] for row in channel.tasks}, {"failed"})

    def test_work_root_inside_repo_is_refused(self):
        with self.assertRaises(ValueError):
            Dispatcher(FakeChannel([]), self.agents, work_root=REPO / "tmp")


class IrreversibleTests(Base):
    def test_task_body_and_result_are_checked(self):
        rows = [task(str(n), "for_codex") for n in range(1, 6)]
        rows[0]["Task"] = "외부 파일을 삭제하고 결제 확정"
        rows[1]["Task"] = "Delete the old folder"
        rows[2]["Body"] = "please purchase the license"
        rows[3]["Result"] = "next step: send a message to the client"
        rows[4]["Task"] = "delete해 줘"
        channel = FakeChannel(rows)

        self.run_hub(channel)

        self.assertEqual(self.calls, [])
        self.assertEqual({row["Status"] for row in channel.tasks}, {"need_user"})
        self.assertEqual(channel.tasks[3]["Result"], "next step: send a message to the client")

    def test_ordinary_words_are_not_blocked(self):
        row = task("1", "for_codex")
        row["Task"] = "check the output format and payload of the undeletable list"

        self.run_hub(FakeChannel([row]))

        self.assertEqual(len(self.calls), 1)


class RunningStateTests(Base):
    def test_claim_writes_host_and_time(self):
        seen = []

        class Spy(FakeChannel):
            def claim(self, task_id, expected_status, running):
                seen.append(running)
                return super().claim(task_id, expected_status, running)

        self.run_hub(Spy([task("1", "for_codex")]))

        self.assertEqual(seen, [RUNNING])

    def test_old_running_rows_are_marked_stale_and_never_rerun(self):
        channel = FakeChannel([
            task("1", "running:codex@pc:2026-12-23T11:00:00Z"),
            task("2", "running:codex@pc:2026-12-23T11:45:00Z"),
            task("3", "running:codex"),
        ])

        result = self.run_hub(channel)

        self.assertEqual(result["stale"], 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(
            [row["Status"] for row in channel.tasks],
            ["stale:codex@pc:2026-12-23T11:00:00Z", "running:codex@pc:2026-12-23T11:45:00Z", "running:codex"],
        )

    def test_github_stale_uses_fixed_label(self):
        body = '<!-- hub-meta\n{"Running": "running:codex@pc:2026-12-23T11:00:00Z"}\n-->'
        gh = FakeGh([issue(1, labels=("running:codex",), body=body)])
        channel = GitHubChannel("owner/repo", runner=gh)

        result = self.run_hub(channel)

        self.assertEqual(result["stale"], 1)
        self.assertEqual([label["name"] for label in gh.issues["1"]["labels"]], ["stale"])
        self.assertEqual(channel.list_tasks()[0]["Status"], "stale:codex@pc:2026-12-23T11:00:00Z")

    def test_sheet_sends_full_running_and_stale_values(self):
        channel = AppsScriptChannel("https://example.invalid/exec", token="test")
        sent = []
        channel._post = lambda action, **payload: sent.append((action, payload)) or {"claimed": True, "marked": True}

        channel.claim("1", "for_codex", RUNNING)
        channel.mark_stale("1", RUNNING, "stale:codex")

        self.assertEqual(sent[0][1]["running"], RUNNING)
        self.assertEqual((sent[1][0], sent[1][1]["status"]), ("stale", "stale:codex"))
        code = (REPO / "apps_script" / "Code.gs").read_text(encoding="utf-8")
        self.assertIn("body.action === 'stale'", code)
        self.assertIn("body.running", code)

    def test_git_pull_only_on_real_runs(self):
        cases = [
            (["--backend", "fake", "--dry-run"], 0),
            (["--backend", "github", "--github-repo", "owner/repo", "--dry-run"], 0),
            (["--backend", "github", "--github-repo", "owner/repo"], 1),
        ]
        summary = {"read": 1, "errors": 0}
        for argv, expected in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(hub, "git_pull_ff_only") as pull, \
                    mock.patch.object(hub.Dispatcher, "run_once", return_value=summary), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hub.main(argv), 0)
                self.assertEqual(pull.call_count, expected)


if __name__ == "__main__":
    unittest.main()
