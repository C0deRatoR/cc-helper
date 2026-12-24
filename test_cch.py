import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).with_name("cch.py")


def load():
    spec = importlib.util.spec_from_file_location("cch", HERE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cch = load()
SID = "11111111-2222-3333-4444-555555555555"
CWD = "/home/me/proj"


def record(**fields) -> str:
    return json.dumps(fields, separators=(",", ":")) + "\n"


def user(content, **extra) -> str:
    return record(type="user", cwd=CWD, message={"content": content}, **extra)


def assistant(*content) -> str:
    return record(type="assistant", cwd=CWD, message={"content": list(content)})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.tmp = tmp
        cch.PROJECTS, cch.CACHE, cch.TRASH = tmp / "projects", tmp / "cache" / "index.json", tmp / "trash"
        cch.PIDFILE = tmp / "picker.pid"
        cch.DATA, cch.SUMMARIES = tmp / "data", tmp / "data" / "summaries.json"
        self.folder = cch.PROJECTS / "-home-me-proj"
        self.folder.mkdir(parents=True)
        self.path = self.folder / f"{SID}.jsonl"

    def write(self, *records: str, age: int = 3600, path: Path | None = None) -> None:
        path = path or self.path
        path.write_text("".join(records))
        old = time.time() - age
        os.utime(path, (old, old))

    def basic(self) -> list[str]:
        return [user("<command-name>/clear"),
                user("fix the login bug"),
                assistant({"type": "text", "text": "Fixed it."},
                          {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}),
                user([{"type": "tool_result", "tool_use_id": "t1", "content": "secret output"}])]

    def only_row(self) -> dict:
        rows = cch.index()
        self.assertEqual(len(rows), 1)
        return rows[0]


class SessionTest(Base):
    def test_title_falls_back_to_first_typed_prompt(self):
        self.write(*self.basic())
        row = self.only_row()
        self.assertEqual((row["id"], row["cwd"], row["title"]), (SID, CWD, "fix the login bug"))

    def test_prompt_sent_with_an_image_counts_as_a_prompt(self):
        self.write(user([{"type": "text", "text": "[Image #1] why is this red"}, {"type": "image"}]))
        self.assertEqual(self.only_row()["title"], "[Image #1] why is this red")

    def test_title_order_custom_then_agent_name_then_ai_title(self):
        self.write(*self.basic(), record(type="ai-title", aiTitle="AI title"))
        self.assertEqual(self.only_row()["title"], "AI title")
        self.write(*self.basic(), record(type="ai-title", aiTitle="AI title"),
                   record(type="agent-name", agentName="agent"))
        self.assertEqual(self.only_row()["title"], "agent")
        self.write(*self.basic(), record(type="custom-title", customTitle="mine"),
                   record(type="agent-name", agentName="agent"), record(type="ai-title", aiTitle="AI"))
        self.assertEqual(self.only_row()["title"], "mine")

    def test_subagents_and_empty_sessions_are_left_out(self):
        self.write(*self.basic())
        sub = self.folder / SID / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-1.jsonl").write_text("".join(self.basic()))
        (self.folder / "99999999-2222-3333-4444-555555555555.jsonl").write_text(record(type="mode"))
        self.only_row()

    def test_cache_is_reused_until_the_file_changes(self):
        self.write(*self.basic())
        self.only_row()
        with mock.patch.object(cch, "scan", side_effect=AssertionError("unchanged file read again")):
            self.only_row()
        self.write(*self.basic(), record(type="ai-title", aiTitle="new"), age=10)
        self.assertEqual(self.only_row()["title"], "new")

    def test_rename_writes_what_claude_n_writes_and_reads_back(self):
        self.write(*self.basic())
        cch.rename(self.only_row(), "Login fix")
        tail = self.path.read_text().splitlines()[-2:]
        self.assertEqual([json.loads(t)["type"] for t in tail], ["custom-title", "agent-name"])
        self.assertEqual(self.only_row()["title"], "Login fix")

    def test_cut_off_lines_are_skipped_and_rename_starts_a_new_line(self):
        cut = '{"type":"cost-state","modelUsage":{"inputTok'  # a session killed mid-write
        self.write(user("fix the login bug"), cut + "\n", assistant({"type": "text", "text": "Fixed it."}), cut)
        row = self.only_row()
        self.assertEqual(row["title"], "fix the login bug")
        cch.rename(row, "Login fix")
        self.assertEqual(self.only_row()["title"], "Login fix")
        self.assertEqual(self.only_row()["mtime"], row["mtime"])  # a rename keeps the list order
        self.assertTrue(self.path.read_text().endswith(cut + "\n" + record(
            type="custom-title", customTitle="Login fix", sessionId=SID) + record(
            type="agent-name", agentName="Login fix", sessionId=SID)))
        self.assertIn("Fixed it.", cch.export(row))

    def test_preview_shows_only_what_was_said(self):
        self.write(*self.basic())
        text = cch.preview(self.only_row())
        self.assertIn("you: fix the login bug", text)
        self.assertIn("claude: Fixed it.", text)
        self.assertNotIn("secret output", text)
        self.assertNotIn("/clear", text)

    def test_find_rejects_anything_but_a_session_id(self):
        with self.assertRaises(SystemExit):
            cch.find("../../etc/passwd")
        with self.assertRaises(SystemExit):
            cch.restore("../../etc/passwd")

    def test_claude_config_dir_is_honored(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere/claude"}):
            self.assertEqual(load().PROJECTS, Path("/elsewhere/claude/projects"))


def claude_reply(stdout: str, returncode: int = 0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


def structured(**output) -> str:
    return json.dumps({"is_error": False, "result": json.dumps(output), "structured_output": output})


class SummaryTest(Base):
    def run_claude(self, stdout, returncode=0):
        with mock.patch.object(cch, "need"), \
                mock.patch.object(cch.subprocess, "run", return_value=claude_reply(stdout, returncode)) as run:
            try:
                return cch.summarize(self.only_row()), run
            except ValueError as e:
                return e, run

    def test_summary_is_stored_and_claude_runs_without_tools_or_saved_sessions(self):
        self.write(*self.basic())
        entry, run = self.run_claude(structured(title="Fix login token expiry.", summary="Fixed  the\nbug."))
        self.assertEqual((entry["title"], entry["summary"]), ("Fix login token expiry", "Fixed the bug."))
        command = run.call_args.args[0]
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--json-schema"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertIn("fix the login bug", run.call_args.kwargs["input"])
        self.assertNotIn("secret output", run.call_args.kwargs["input"])  # tool output never leaves
        self.assertTrue(cch.summary_is_current(self.only_row(), cch.summaries()))
        cch.rename(self.only_row(), "Login fix")  # a rename isn't new conversation
        self.assertTrue(cch.summary_is_current(self.only_row(), cch.summaries()))
        self.write(*self.basic(), user("one more thing"))
        self.assertFalse(cch.summary_is_current(self.only_row(), cch.summaries()))

    def test_bad_replies_are_errors_and_store_nothing(self):
        self.write(*self.basic())
        for stdout, code in (("Not logged in", 1), (json.dumps({"is_error": True, "result": "overloaded"}), 1),
                             (structured(title=" ", summary="x"), 0), (json.dumps({"result": "plain"}), 0)):
            error, _ = self.run_claude(stdout, code)
            self.assertIsInstance(error, ValueError, stdout)
        self.assertEqual(cch.summaries(), {})

    def test_long_sessions_keep_their_start_and_end(self):
        self.write(user("first ask"), assistant({"type": "text", "text": "x" * (cch.SUMMARY_INPUT * 2)}), user("last ask"))
        text = cch.summary_input(self.only_row())
        self.assertLessEqual(len(text), cch.SUMMARY_INPUT + 100)
        self.assertIn("first ask", text)
        self.assertIn("last ask", text)

    def test_auto_waits_for_quiet_sessions_and_renames_only_new_ones(self):
        other = self.folder / "66666666-7777-8888-9999-000000000000.jsonl"
        self.write(*self.basic())                                   # new, quiet for an hour
        self.write(user("still typing"), age=60, path=other)        # new, but active a minute ago
        rows, new = cch.auto_rows(cch.summaries())
        self.assertEqual(([r["id"] for r in rows], new), ([SID], {SID}))
        reply = claude_reply(structured(title="Login token fix", summary="Fixed it."))
        with mock.patch.object(cch, "need"), mock.patch.object(cch.subprocess, "run", return_value=reply):
            cch.main(["summarize", "--auto"])
            self.assertEqual(cch.find(SID)["title"], "Login token fix")
            cch.rename(cch.find(SID), "My own name")
            with self.path.open("a") as f:                          # it grows: summary only, name stays
                f.write(user("one more thing"))
            os.utime(self.path, (time.time() - 3600,) * 2)
            rows, new = cch.auto_rows(cch.summaries())
            self.assertEqual(([r["id"] for r in rows], new), ([SID], set()))
            cch.main(["summarize", "--auto"])
        self.assertTrue(cch.summary_is_current(cch.find(SID), cch.summaries()))
        self.assertEqual(cch.find(SID)["title"], "My own name")

    def test_new_sessions_join_the_group_claude_picks_from_the_existing_ones(self):
        other = self.folder / "66666666-7777-8888-9999-000000000000.jsonl"
        self.write(record(type="custom-title", customTitle="Auth · Old login work"), user("x"), path=other)
        self.write(*self.basic())
        reply = claude_reply(structured(title="Login token fix", summary="Fixed it.", group=" Auth "))
        with mock.patch.object(cch, "need"), mock.patch.object(cch.subprocess, "run", return_value=reply) as run:
            entry = cch.summarize(cch.find(SID))
        self.assertIn("Existing groups: Auth", run.call_args.args[0][-1])
        self.assertEqual(entry["group"], "Auth")
        cch.apply_title(cch.find(SID), entry)
        self.assertEqual(cch.find(SID)["title"], "Auth · Login token fix")
        cch.apply_title(cch.find(SID), {**entry, "group": "Web"})  # a grouped session keeps its group
        self.assertEqual(cch.find(SID)["title"], "Auth · Login token fix")
        for bad in ("", "a · b", "x" * 40):
            self.assertIsNone(cch.clean_group(bad))

    def test_apply_title_keeps_the_group(self):
        self.write(*self.basic())
        cch.apply_title(self.only_row(), {"title": "Login fix"})
        self.assertEqual(self.only_row()["title"], "Login fix")
        cch.rename(self.only_row(), "Auth · old name")
        cch.apply_title(self.only_row(), {"title": "Token expiry fix"})
        self.assertEqual(self.only_row()["title"], "Auth · Token expiry fix")
        cch.apply_title(self.only_row(), {"title": "Auth: login page redesign"})
        self.assertEqual(self.only_row()["title"], "Auth · Login page redesign")


class TrashTest(Base):
    def test_delete_moves_session_and_its_folder_to_trash_and_restore_brings_it_back(self):
        self.write(*self.basic())
        (self.folder / SID / "subagents").mkdir(parents=True)
        dest = cch.trash(self.only_row())
        self.assertTrue((dest / f"{SID}.jsonl").exists())
        self.assertTrue((dest / SID / "subagents").is_dir())
        self.assertEqual(cch.index(), [])
        cch.restore(SID)
        self.assertTrue((self.folder / SID / "subagents").is_dir())
        self.assertEqual(self.only_row()["id"], SID)

    def test_purge_deletes_only_what_was_trashed_long_enough_ago(self):
        self.write(*self.basic())
        (self.folder / SID).mkdir()
        cch.save_summary(SID, {"title": "t", "summary": "s", "size": 1})
        cch.trash(self.only_row())
        self.assertEqual(cch.purge(1), (0, 0))  # trashed just now
        count, freed = cch.purge(0)
        self.assertEqual(count, 1)
        self.assertGreater(freed, 0)
        self.assertEqual((list(cch.TRASH.iterdir()), cch.summaries()), ([], {}))

    def test_restore_refuses_to_overwrite(self):
        self.write(*self.basic())
        dest = cch.trash(self.only_row())
        self.write(*self.basic())
        with self.assertRaises(SystemExit):
            cch.restore(SID)
        self.assertTrue((dest / f"{SID}.jsonl").exists())

    def test_delete_refuses_a_session_written_just_now(self):
        self.write(*self.basic(), age=5)
        with self.assertRaises(ValueError):
            cch.trash(self.only_row())
        self.assertTrue(self.path.exists())

    def test_prune_picks_only_old_sessions_and_spares_recent_ones(self):
        self.write(*self.basic(), age=40 * cch.DAY)
        recent = self.folder / "99999999-2222-3333-4444-555555555555.jsonl"
        self.write(*self.basic(), age=5, path=recent)
        self.assertEqual([r["id"] for r in cch.old_sessions(30)], [SID])
        with mock.patch("builtins.input", return_value="y"), mock.patch("builtins.print"):
            cch.prune(0)  # everything is "old", but the session written just now is still protected
        self.assertFalse(self.path.exists())
        self.assertTrue(recent.exists())


class ReviewTest(Base):
    def edited(self) -> list[str]:
        return [user("tidy up"),
                assistant({"type": "tool_use", "id": "e1", "name": "Edit",
                           "input": {"file_path": f"{CWD}/a.py", "old_string": "x = 1\n", "new_string": "x = 2\n",
                                     "replace_all": False}}),
                user([{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]),
                assistant({"type": "tool_use", "id": "e2", "name": "Edit",
                           "input": {"file_path": f"{CWD}/a.py", "old_string": "nope", "new_string": "never"}}),
                user([{"type": "tool_result", "tool_use_id": "e2", "content": "String not found", "is_error": True}]),
                assistant({"type": "tool_use", "id": "w1", "name": "Write",
                           "input": {"file_path": f"{CWD}/new.txt", "content": "hello\n"}}),
                assistant({"type": "text", "text": "Done."})]

    def test_edits_keep_order_and_skip_failed_calls(self):
        self.write(*self.edited())
        changes = cch.edits(self.only_row())
        self.assertEqual([(c["tool"], Path(c["file"]).name) for c in changes], [("Edit", "a.py"), ("Write", "new.txt")])

    def test_diff_shows_removed_and_added_lines(self):
        self.write(*self.edited())
        text = cch.render_diff(cch.edits(self.only_row()), color=False)
        self.assertIn("-x = 1", text)
        self.assertIn("+x = 2", text)
        self.assertIn("+hello", text)
        self.assertIn("Write 2/2 (whole file)", text)
        self.assertNotIn("never", text)

    def test_export_is_markdown_without_tool_output(self):
        self.write(*self.basic())
        text = cch.export(self.only_row())
        self.assertTrue(text.startswith("# fix the login bug\n"))
        self.assertIn("## You\n\nfix the login bug", text)
        self.assertIn("## Claude\n\nFixed it.\n\n> Bash pytest -q", text)
        self.assertNotIn("secret output", text)
        self.assertNotIn("/clear", text)
        self.assertEqual(text.count("## Claude"), 1)


class LaunchTest(Base):
    def test_terminal_order_env_then_xdg_terminal_exec_then_error(self):
        with mock.patch.dict(os.environ, {"CCH_TERMINAL": "alacritty -e"}):
            self.assertEqual(cch.terminal(), ["alacritty", "-e"])
            self.assertEqual(cch.terminal("CCH_TOGGLE_TERMINAL"), ["alacritty", "-e"])
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(cch.shutil, "which", return_value="/x"):
            self.assertEqual(cch.terminal(), ["xdg-terminal-exec"])
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(cch.shutil, "which", return_value=None):
            with self.assertRaises(SystemExit):
                cch.terminal()

    def test_claude_args_are_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cch.claude_command(SID), ["claude", "--resume", SID])
        with mock.patch.dict(os.environ, {"CCH_CLAUDE_ARGS": "--dangerously-skip-permissions"}):
            self.assertEqual(cch.claude_command(SID), ["claude", "--dangerously-skip-permissions", "--resume", SID])

    def test_toggle_closes_a_running_picker_and_ignores_a_stale_pid(self):
        picker = subprocess.Popen(["sleep", "30", "cch", "pick"])  # stands in for `cch pick --spawn`
        try:
            cch.PIDFILE.write_text(str(picker.pid))
            cch.toggle()
            self.assertEqual(picker.wait(timeout=5), -15)
            self.assertFalse(cch.PIDFILE.exists())
        finally:
            picker.kill()
            picker.wait()
        other = subprocess.Popen(["sleep", "30"])  # a reused PID that isn't the picker
        try:
            cch.PIDFILE.write_text(str(other.pid))
            with mock.patch.object(cch, "launch") as launch, \
                    mock.patch.dict(os.environ, {"CCH_TERMINAL": "kitty"}):
                cch.toggle()
            self.assertIsNone(other.poll())
            launch.assert_called_once_with(["kitty", *cch.ME, "pick", "--spawn"])
        finally:
            other.kill()
            other.wait()


if __name__ == "__main__":
    unittest.main()
