#!/usr/bin/env python3
"""
Tests for rerun-dead-shift.py.

Run: python3 scripts/test_rerun_dead_shift.py

Same shape as test_notify_shift_outcome.py: the real script runs as a
subprocess against real HTTP servers standing in for GitHub and for Slack.
The two questions worth answering here are "does it re-run the runs it should
and only those" and "does it ever announce a re-run that didn't happen", and
the second one is only interesting when a real request really is refused.

The one thing these cannot cover: whether GitHub lets the workflow's own
GITHUB_TOKEN re-run a shift, and whether the second attempt's completion comes
back round to the watcher. That needs a shift to fail on `main`.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "rerun-dead-shift.py"

FAILED_RUN = {
    "id": 33819369404,
    "name": "Richmond",
    "conclusion": "failure",
    "event": "schedule",
    "head_branch": "main",
    "run_attempt": 1,
    "run_started_at": "2026-09-03T23:50:00Z",
    "updated_at": "2026-09-03T23:59:01Z",
    "html_url": "https://github.com/committed-nightly/ops/actions/runs/33819369404",
}


# The real one, from run 46286323437 attempt 2's kept transcript, word for word.
LIMIT_RESULT = "You've hit your 5-hour limit · resets 6:30pm (UTC)"

# Jen on 11-29: attempt 1 ended 16:51:43, the watcher looked at about 16:52.
LIMITED_RUN = {
    **FAILED_RUN,
    "id": 46286323437,
    "name": "Jen",
    "updated_at": "2026-11-29T16:51:43Z",
}
WATCHER_LOOKS = datetime(2026, 11, 29, 16, 52, 30, tzinfo=timezone.utc).timestamp()
EXPECTED_RERUN_AT = int(datetime(2026, 11, 29, 18, 32, tzinfo=timezone.utc).timestamp())


def transcript_zip(result, is_error=True):
    messages = [
        {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": result}]}},
        {"type": "result", "subtype": "success", "is_error": is_error, "result": result},
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("transcript.json", json.dumps(messages))
    return buffer.getvalue()


class FakeApis(BaseHTTPRequestHandler):
    """Slack on /api/*, GitHub on /repos/*, told what to say by each test."""

    slack_status = 200
    slack_body = '{"ok": true, "ts": "1788450759.477099"}'
    github_status = 201
    github_body = ""
    slack_received = []
    github_received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8")
        record = {
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "body": json.loads(raw) if raw else {},
        }
        if self.path.startswith("/repos/"):
            FakeApis.github_received.append(record)
            status, body = FakeApis.github_status, FakeApis.github_body
        else:
            FakeApis.slack_received.append(record)
            status, body = FakeApis.slack_status, FakeApis.slack_body

        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    # GET side: the artifact listing, the zip (a 302, like GitHub's), the
    # blob store it points at, and the run itself for --after-wait.
    artifacts = []
    blob = b""
    run_state = {"run_attempt": 1, "status": "completed"}
    get_received = []

    def do_GET(self):
        FakeApis.get_received.append(
            {"path": self.path, "auth": self.headers.get("Authorization")}
        )
        if self.path.startswith("/repos/") and "/artifacts?" in self.path:
            self.reply(200, json.dumps({"artifacts": FakeApis.artifacts}).encode())
        elif self.path.startswith("/repos/") and self.path.endswith("/zip"):
            self.send_response(302)
            self.send_header("Location", f"http://{self.headers['Host']}/blob/signed?sig=abc")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path.startswith("/blob/"):
            # Azure refuses a signed URL that also carries a bearer token.
            if self.headers.get("Authorization"):
                self.reply(400, b"<Error>AuthenticationFailed</Error>")
            else:
                self.reply(200, FakeApis.blob, "application/zip")
        elif self.path.startswith("/repos/") and "/actions/runs/" in self.path:
            self.reply(200, json.dumps(FakeApis.run_state).encode())
        else:
            self.reply(404, b'{"message": "Not Found"}')

    def reply(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RerunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeApis)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeApis.slack_status = 200
        FakeApis.slack_body = '{"ok": true, "ts": "1788450759.477099"}'
        FakeApis.github_status = 201
        FakeApis.github_body = ""
        FakeApis.slack_received = []
        FakeApis.github_received = []
        FakeApis.artifacts = []
        FakeApis.blob = b""
        FakeApis.run_state = {"run_attempt": 1, "status": "completed"}
        FakeApis.get_received = []

    def keep_transcript(self, run, result, attempt=1, who="jen"):
        FakeApis.artifacts = [
            # A different attempt's transcript, which must not be the one read.
            {
                "name": f"transcript-{who}-{run['id']}-{attempt + 1}",
                "archive_download_url": f"{self.base}/repos/committed-nightly/ops/actions/artifacts/2/zip",
            },
            {
                "name": f"transcript-{who}-{run['id']}-{attempt}",
                "archive_download_url": f"{self.base}/repos/committed-nightly/ops/actions/artifacts/1/zip",
            },
        ]
        FakeApis.blob = transcript_zip(result)

    def run_limited(self, result=LIMIT_RESULT, run=LIMITED_RUN, now=WATCHER_LOOKS, **overrides):
        self.keep_transcript(run, result)
        with tempfile.NamedTemporaryFile("r", suffix=".out") as out:
            outcome = self.run_script(run, NOW=str(now), GITHUB_OUTPUT=out.name, **overrides)
            return outcome, out.read()

    def run_script(self, run, *args, **overrides):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_INCIDENTS": "C0BUB0WCBJ5",
            "SLACK_API_BASE": f"{self.base}/api",
            "GITHUB_API_BASE": self.base,
            "GITHUB_TOKEN": "ghs-test",
            "GITHUB_REPOSITORY": "committed-nightly/ops",
            "INCIDENT_TS": "1788450759.477099",
            "WORKFLOW_RUN": run if isinstance(run, str) else json.dumps(run),
        }
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def slack_text(self):
        self.assertEqual(len(FakeApis.slack_received), 1)
        return FakeApis.slack_received[0]["body"]["text"]

    # --- the run it exists for ---------------------------------------------

    def test_first_failure_is_rerun(self):
        result = self.run_script(FAILED_RUN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        sent = FakeApis.github_received[0]
        self.assertEqual(
            sent["path"],
            "/repos/committed-nightly/ops/actions/runs/33819369404/rerun",
        )
        self.assertEqual(sent["auth"], "Bearer ghs-test")
        self.assertIn("Re-running", self.slack_text())
        self.assertIn("attempt 2", self.slack_text())

    def test_the_reply_is_threaded_under_the_incident(self):
        self.run_script(FAILED_RUN)
        body = FakeApis.slack_received[0]["body"]
        self.assertEqual(body["thread_ts"], "1788450759.477099")
        self.assertEqual(body["channel"], "C0BUB0WCBJ5")

    def test_no_incident_ts_still_posts(self):
        """A notifier that fell over must not also suppress the re-run."""
        result = self.run_script(FAILED_RUN, INCIDENT_TS=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("thread_ts", FakeApis.slack_received[0]["body"])
        self.assertEqual(len(FakeApis.github_received), 1)

    # --- the runs it refuses to touch ---------------------------------------

    def test_second_attempt_is_not_rerun(self):
        result = self.run_script({**FAILED_RUN, "run_attempt": 2})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertIn("attempt 2", self.slack_text())
        self.assertIn("Not re-running", self.slack_text())

    def test_a_long_chain_of_attempts_is_not_rerun(self):
        self.run_script({**FAILED_RUN, "run_attempt": 7})
        self.assertEqual(FakeApis.github_received, [])

    def test_cancelled_is_not_rerun(self):
        result = self.run_script({**FAILED_RUN, "conclusion": "cancelled"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertIn("on purpose", self.slack_text())

    def test_timed_out_is_not_rerun(self):
        self.run_script({**FAILED_RUN, "conclusion": "timed_out"})
        self.assertEqual(FakeApis.github_received, [])
        self.assertIn("time budget", self.slack_text())

    def test_conclusions_nobody_enumerated_are_not_rerun(self):
        """New GitHub conclusions must default to leaving it alone."""
        for conclusion in ("startup_failure", "stale", "action_required", "neutral"):
            with self.subTest(conclusion=conclusion):
                self.setUp()
                result = self.run_script({**FAILED_RUN, "conclusion": conclusion})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(FakeApis.github_received, [])
                self.assertIn("Not re-running", self.slack_text())

    def test_null_conclusion_is_not_rerun(self):
        self.run_script({**FAILED_RUN, "conclusion": None})
        self.assertEqual(FakeApis.github_received, [])
        self.assertIn("no conclusion", self.slack_text())

    def test_every_declined_reply_carries_the_manual_command(self):
        for conclusion in ("cancelled", "timed_out", "startup_failure"):
            with self.subTest(conclusion=conclusion):
                self.setUp()
                self.run_script({**FAILED_RUN, "conclusion": conclusion})
                self.assertIn(
                    "gh run rerun 33819369404 --repo committed-nightly/ops",
                    self.slack_text(),
                )

    # --- the switch ----------------------------------------------------------

    def test_off_switch_stops_the_rerun_but_not_the_reply(self):
        for value in ("off", "OFF", " off ", "0", "false", "no"):
            with self.subTest(value=value):
                self.setUp()
                result = self.run_script(FAILED_RUN, SHIFT_AUTO_RERUN=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(FakeApis.github_received, [])
                self.assertIn("switched off", self.slack_text())

    def test_unset_switch_means_on(self):
        result = self.run_script(FAILED_RUN, SHIFT_AUTO_RERUN=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)

    def test_anything_that_is_not_off_means_on(self):
        self.run_script(FAILED_RUN, SHIFT_AUTO_RERUN="yes please")
        self.assertEqual(len(FakeApis.github_received), 1)

    # --- staying quiet -------------------------------------------------------

    def test_a_clean_run_says_nothing(self):
        """The watcher didn't post, so there is no thread to reply in."""
        result = self.run_script({**FAILED_RUN, "conclusion": "success"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.slack_received, [])
        self.assertEqual(FakeApis.github_received, [])

    def test_a_recovered_rerun_says_nothing(self):
        result = self.run_script(
            {**FAILED_RUN, "conclusion": "success", "run_attempt": 2}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.slack_received, [])

    def test_skipped_says_nothing(self):
        self.run_script({**FAILED_RUN, "conclusion": "skipped"})
        self.assertEqual(FakeApis.slack_received, [])

    def test_a_quiet_run_needs_no_credentials(self):
        result = self.run_script(
            {**FAILED_RUN, "conclusion": "success"},
            SLACK_BOT_TOKEN=None,
            GITHUB_TOKEN=None,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- never claiming a re-run that didn't happen ---------------------------

    def test_github_refusing_is_reported_not_announced(self):
        """403 here is the missing actions:write permission, the likeliest fault."""
        FakeApis.github_status = 403
        FakeApis.github_body = '{"message": "Resource not accessible by integration"}'
        result = self.run_script(FAILED_RUN)
        self.assertEqual(result.returncode, 1)
        text = self.slack_text()
        self.assertIn("could not", text)
        self.assertIn("403", text)
        self.assertIn("Resource not accessible by integration", text)
        self.assertNotIn("Re-running", text)
        self.assertIn("gh run rerun 33819369404", text)

    def test_unreachable_github_is_reported_not_announced(self):
        result = self.run_script(FAILED_RUN, GITHUB_API_BASE="http://127.0.0.1:1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not reach GitHub", self.slack_text())
        self.assertNotIn("Re-running", self.slack_text())

    def test_github_conflict_is_reported(self):
        FakeApis.github_status = 409
        FakeApis.github_body = '{"message": "This run is already in progress"}'
        result = self.run_script(FAILED_RUN)
        self.assertEqual(result.returncode, 1)
        self.assertIn("409", self.slack_text())

    # --- failing loudly ------------------------------------------------------

    def test_slack_refusing_with_http_200_is_a_failure(self):
        FakeApis.slack_body = '{"ok": false, "error": "channel_not_found"}'
        result = self.run_script(FAILED_RUN)
        self.assertEqual(result.returncode, 1)
        self.assertIn("channel_not_found", result.stderr)

    def test_slack_non_json_body_is_a_failure(self):
        FakeApis.slack_body = "<html>proxy says no</html>"
        result = self.run_script(FAILED_RUN)
        self.assertEqual(result.returncode, 1)
        self.assertIn("non-JSON", result.stderr)

    def test_missing_github_token_is_a_failure(self):
        result = self.run_script(FAILED_RUN, GITHUB_TOKEN=None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("GITHUB_TOKEN", result.stderr)
        self.assertEqual(FakeApis.github_received, [])

    def test_missing_slack_channel_is_a_failure(self):
        result = self.run_script({**FAILED_RUN, "conclusion": "cancelled"},
                                 SLACK_INCIDENTS=None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("SLACK_INCIDENTS", result.stderr)

    def test_malformed_event_is_a_failure(self):
        result = self.run_script("not json at all")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not valid JSON", result.stderr)

    def test_missing_event_is_a_failure(self):
        result = self.run_script(FAILED_RUN, WORKFLOW_RUN=None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("WORKFLOW_RUN", result.stderr)

    # --- degrading rather than crashing --------------------------------------

    def test_a_sparse_event_still_decides(self):
        result = self.run_script({"conclusion": "failure", "id": 1})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertIn("The shift", self.slack_text())

    def test_a_non_integer_attempt_is_not_rerun(self):
        result = self.run_script({**FAILED_RUN, "run_attempt": "2"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])

    # --- the usage limit ------------------------------------------------------

    def test_a_limit_waits_for_the_reset_instead_of_rerunning(self):
        """The 11-29 run, replayed: no re-run now, a re-run at 18:32."""
        result, output = self.run_limited()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertEqual(output.strip(), f"rerun_at={EXPECTED_RERUN_AT}")
        text = self.slack_text()
        self.assertIn("18:32 UTC", text)
        self.assertIn(LIMIT_RESULT, text)
        self.assertNotIn("Re-running", text)
        self.assertEqual(FakeApis.slack_received[0]["body"]["thread_ts"], "1788450759.477099")

    def test_it_reads_the_failed_attempts_transcript_and_not_another(self):
        self.run_limited()
        zips = [g["path"] for g in FakeApis.get_received if g["path"].endswith("/zip")]
        self.assertEqual(zips, ["/repos/committed-nightly/ops/actions/artifacts/1/zip"])

    def test_the_signed_blob_url_is_fetched_without_credentials(self):
        """If the token followed the redirect, the fake blob store answers 400."""
        self.run_limited()
        blobs = [g for g in FakeApis.get_received if g["path"].startswith("/blob/")]
        self.assertEqual(len(blobs), 1)
        self.assertIsNone(blobs[0]["auth"])
        listing = [g for g in FakeApis.get_received if "/artifacts?" in g["path"]]
        self.assertEqual(listing[0]["auth"], "Bearer ghs-test")

    def test_a_reset_after_midnight_is_tomorrow(self):
        run = {**LIMITED_RUN, "updated_at": "2026-11-29T23:50:00Z"}
        looks = datetime(2026, 11, 29, 23, 51, tzinfo=timezone.utc).timestamp()
        _, output = self.run_limited("You've hit your 5-hour limit · resets 12:30am (UTC)", run, looks)
        expected = int(datetime(2026, 11, 30, 0, 32, tzinfo=timezone.utc).timestamp())
        self.assertEqual(output.strip(), f"rerun_at={expected}")

    def test_noon_and_hours_without_minutes(self):
        run = {**LIMITED_RUN, "updated_at": "2026-11-29T09:00:00Z"}
        looks = datetime(2026, 11, 29, 9, 1, tzinfo=timezone.utc).timestamp()
        _, output = self.run_limited("You've hit your 5-hour limit · resets 12pm (UTC)", run, looks)
        expected = int(datetime(2026, 11, 29, 12, 2, tzinfo=timezone.utc).timestamp())
        self.assertEqual(output.strip(), f"rerun_at={expected}")

    def test_moss_on_11_15_would_have_waited_ten_minutes(self):
        """logbook#76: re-run at 23:20, limit reset 23:30."""
        run = {**LIMITED_RUN, "id": 43773571478, "name": "Moss", "updated_at": "2026-11-15T23:20:38Z"}
        looks = datetime(2026, 11, 15, 23, 20, 50, tzinfo=timezone.utc).timestamp()
        self.keep_transcript(run, "You've hit your 5-hour limit · resets 11:30pm (UTC)", who="moss")
        with tempfile.NamedTemporaryFile("r") as out:
            result = self.run_script(run, NOW=str(looks), GITHUB_OUTPUT=out.name)
            output = out.read()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertIn("23:32 UTC", self.slack_text())
        self.assertTrue(output.startswith("rerun_at="))

    def test_a_reset_already_past_reruns_now(self):
        late = datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc).timestamp()
        result, output = self.run_limited(now=late)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertEqual(output, "")
        self.assertIn("Re-running", self.slack_text())

    def test_a_reset_too_far_off_is_declined_with_the_time(self):
        run = {**LIMITED_RUN, "updated_at": "2026-11-29T16:51:43Z"}
        result, output = self.run_limited("You've hit your 5-hour limit · resets 11pm (UTC)", run)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertEqual(output, "")
        text = self.slack_text()
        self.assertIn("Not re-running", text)
        self.assertIn("23:00 UTC", text)
        self.assertIn("gh run rerun 46286323437 --repo committed-nightly/ops", text)

    def test_a_limit_with_a_reset_it_cannot_read_is_declined_not_rerun(self):
        """A weekly limit names a date, in a form nobody here has seen yet."""
        for wording in (
            "You've hit your weekly limit · resets Dec 3, 6pm (UTC)",
            "You've hit your 5-hour limit · resets 6:30pm (PST)",
            "You've hit your 5-hour limit",
            "You've hit your 5-hour limit · resets 13:30pm (UTC)",
        ):
            with self.subTest(wording=wording):
                self.setUp()
                result, output = self.run_limited(wording)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(FakeApis.github_received, [])
                self.assertEqual(output, "")
                self.assertIn("can read", self.slack_text())
                self.assertIn(wording, self.slack_text())

    def test_a_failure_that_is_not_a_limit_reruns_now(self):
        result, output = self.run_limited("API Error: 500 Internal Server Error")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertEqual(output, "")

    def test_no_transcript_falls_back_to_rerunning_now(self):
        """Preflight dying keeps no transcript; that run still deserves its retry."""
        result = self.run_script(LIMITED_RUN, NOW=str(WATCHER_LOOKS))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertIn("kept no transcript", result.stdout)

    def test_an_unreadable_transcript_falls_back_to_rerunning_now(self):
        self.keep_transcript(LIMITED_RUN, LIMIT_RESULT)
        FakeApis.blob = b"this is not a zip"
        result = self.run_script(LIMITED_RUN, NOW=str(WATCHER_LOOKS))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertIn("could not read the transcript", result.stdout)

    def test_a_limit_on_attempt_2_is_left_alone_without_looking(self):
        result, _ = self.run_limited(run={**LIMITED_RUN, "run_attempt": 2})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(FakeApis.github_received, [])
        self.assertEqual(FakeApis.get_received, [])
        self.assertIn("attempt 2", self.slack_text())

    def test_the_off_switch_wins_over_a_limit(self):
        result, output = self.run_limited(SHIFT_AUTO_RERUN="off")
        self.assertEqual(output, "")
        self.assertIn("switched off", self.slack_text())

    # --- after the wait ------------------------------------------------------

    def after_wait(self, **overrides):
        env = {"RERUN_AT": str(EXPECTED_RERUN_AT), "NOW": str(EXPECTED_RERUN_AT + 1), **overrides}
        return self.run_script(LIMITED_RUN, "--after-wait", **env)

    def test_after_the_wait_it_reruns(self):
        result = self.after_wait()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(FakeApis.github_received), 1)
        self.assertEqual(
            FakeApis.github_received[0]["path"],
            "/repos/committed-nightly/ops/actions/runs/46286323437/rerun",
        )
        self.assertIn("Re-running", self.slack_text())
        self.assertEqual(FakeApis.slack_received[0]["body"]["thread_ts"], "1788450759.477099")

    def test_after_the_wait_it_stands_down_if_someone_got_there_first(self):
        for state in ({"run_attempt": 2, "status": "completed"},
                      {"run_attempt": 2, "status": "in_progress"},
                      {"run_attempt": 1, "status": "in_progress"}):
            with self.subTest(state=state):
                self.setUp()
                FakeApis.run_state = state
                result = self.after_wait()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(FakeApis.github_received, [])
                self.assertIn("got there first", self.slack_text())

    def test_after_the_wait_a_refusal_is_reported_not_announced(self):
        FakeApis.github_status = 403
        FakeApis.github_body = '{"message": "Resource not accessible by integration"}'
        result = self.after_wait()
        self.assertEqual(result.returncode, 1)
        self.assertIn("403", self.slack_text())
        self.assertNotIn("Re-running", self.slack_text())

    def test_after_the_wait_it_actually_sleeps(self):
        result = self.after_wait(NOW=str(EXPECTED_RERUN_AT - 1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sleeping 1s", result.stdout)

    def test_after_the_wait_needs_a_time(self):
        result = self.run_script(LIMITED_RUN, "--after-wait")
        self.assertEqual(result.returncode, 1)
        self.assertIn("RERUN_AT", result.stderr)
        self.assertEqual(FakeApis.github_received, [])

    def test_unknown_arguments_are_refused(self):
        result = self.run_script(LIMITED_RUN, "--now")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--after-wait", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
