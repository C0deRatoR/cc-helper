import http.client
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import test_cch
from test_cch import SID, Base, assistant, user

sys.modules["cch"] = test_cch.cch  # cch_ui must patch-share the module the tests point at tmp dirs
import cch_ui  # noqa: E402

cch = test_cch.cch
OTHER = "66666666-7777-8888-9999-000000000000"


class UiTest(Base):
    def setUp(self):
        super().setUp()
        self.write(user("fix the login bug"), assistant({"type": "text", "text": "Fixed it."}))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), cch_ui.Handler)
        self.port = self.server.server_address[1]
        cch_ui.Handler.token = "tok"
        cch_ui.Handler.hosts = {f"127.0.0.1:{self.port}"}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, host=None, token="tok"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {"Host": host or f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if token:
            headers["X-CCH-Token"] = token
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, (json.loads(data) if res.getheader("Content-Type") == "application/json" else data)

    def title(self):
        return self.only_row()["title"]

    def test_groups_come_from_the_title_prefix_else_the_project(self):
        self.assertEqual(cch_ui.split_title({"title": "Hiring · Fix import", "cwd": "/x/proj"}), ("Hiring", "Fix import"))
        self.assertEqual(cch_ui.split_title({"title": "fix the login bug", "cwd": "/x/proj"}), ("proj", "fix the login bug"))

    def test_page_carries_the_token_and_lists_sessions(self):
        status, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'const TOKEN = "tok"', page)
        status, data = self.call("GET", "/api/sessions")
        self.assertEqual([s["name"] for s in data["sessions"]], ["fix the login bug"])

    def test_other_hosts_are_refused(self):  # DNS rebinding: an attacker's name pointing at 127.0.0.1
        self.assertEqual(self.call("GET", "/api/sessions", host="evil.example:80")[0], 403)
        self.assertEqual(self.call("POST", "/api/rename", {"id": SID, "name": "x"}, host="evil.example")[0], 403)

    def test_writes_need_the_token(self):
        status, _ = self.call("POST", "/api/rename", {"id": SID, "name": "Hacked"}, token=None)
        self.assertEqual(status, 403)
        self.assertEqual(self.title(), "fix the login bug")

    def test_rename_and_move_to_group_keep_the_name(self):
        self.assertEqual(self.call("POST", "/api/rename", {"id": SID, "name": "  Login   fix "})[0], 200)
        self.assertEqual(self.title(), "Login fix")
        self.assertEqual(self.call("POST", "/api/group", {"ids": [SID], "group": "Auth"})[0], 200)
        self.assertEqual(self.title(), "Auth · Login fix")
        self.call("POST", "/api/group", {"ids": [SID], "group": "Web"})
        self.assertEqual(self.title(), "Web · Login fix")

    def test_bad_input_is_rejected_without_writing(self):
        self.assertEqual(self.call("POST", "/api/rename", {"id": SID, "name": "   "})[0], 400)
        self.assertEqual(self.call("POST", "/api/group", {"ids": [SID], "group": "a · b"})[0], 400)
        self.assertEqual(self.call("POST", "/api/rename", {"id": "../../etc/passwd", "name": "x"})[0], 404)
        self.assertEqual(self.call("POST", "/api/rename", {"id": OTHER, "name": "x"})[0], 404)
        self.assertEqual(self.call("POST", "/api/trash", {"ids": []})[0], 400)
        self.assertEqual(self.call("GET", f"/api/transcript/{OTHER}")[0], 404)
        self.assertEqual(self.title(), "fix the login bug")

    def test_trash_refuses_an_open_session_and_moves_an_old_one(self):
        self.write(user("fix the login bug"), age=0)
        status, data = self.call("POST", "/api/trash", {"ids": [SID]})
        self.assertEqual(status, 400)
        self.assertIn("may still be open", data["error"])
        self.write(user("fix the login bug"))
        self.assertEqual(self.call("POST", "/api/trash", {"ids": [SID]})[0], 200)
        self.assertEqual(cch.index(), [])

    def test_resume_reports_a_missing_terminal(self):
        with mock.patch.object(cch, "folder", return_value="/tmp"), mock.patch.dict("os.environ", {}, clear=True), \
                mock.patch.object(cch.shutil, "which", return_value=None):
            status, data = self.call("POST", "/api/resume", {"id": SID})
        self.assertEqual(status, 400)
        self.assertIn("CCH_TERMINAL", data["error"])

    def test_summarize_and_use_the_suggested_title(self):
        self.call("POST", "/api/group", {"ids": [SID], "group": "Auth"})
        self.assertEqual(self.call("POST", "/api/retitle", {"id": SID})[0], 400)  # nothing suggested yet
        reply = test_cch.claude_reply(test_cch.structured(title="Login token fix", summary="Fixed it."))
        with mock.patch.object(cch, "need"), mock.patch.object(cch.subprocess, "run", return_value=reply):
            self.assertEqual(self.call("POST", "/api/summarize", {"id": SID})[0], 200)
        session = self.call("GET", "/api/sessions")[1]["sessions"][0]
        self.assertEqual((session["summary"], session["suggested"], session["summaryCurrent"]),
                         ("Fixed it.", "Auth · Login token fix", True))
        self.assertEqual(self.title(), "Auth · fix the login bug")  # summarizing alone renames nothing
        self.assertEqual(self.call("POST", "/api/retitle", {"id": SID})[0], 200)
        self.assertEqual(self.title(), "Auth · Login token fix")

    def test_transcript_and_edits(self):
        status, data = self.call("GET", f"/api/transcript/{SID}")
        self.assertIn("## You\n\nfix the login bug", data["markdown"])
        self.assertEqual(self.call("GET", f"/api/edits/{SID}")[1], {"files": []})


if __name__ == "__main__":
    unittest.main()
