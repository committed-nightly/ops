#!/usr/bin/env python3
"""
Give a shift that died one automatic second attempt, and say so in #incidents.

A shift that fails at 03:00 currently sits there until a person notices and
presses the button. That has happened twice: run 33769793117 was re-run by
hand 18 minutes later (and failed again), and run 33819369404 failed at 23:59
and was re-run at 06:48 the next morning, where it succeeded. The second one
is the whole argument for this script — a night was lost to a button nobody
was awake to press.

It runs after notify-shift-outcome.py, in the same watcher run, and replies in
that message's thread. It never posts top-level noise of its own: if the
watcher had nothing to say about a run, neither does this.

## What it re-runs, and why so little

Only `failure`, only on attempt 1. Everything else gets a line in the thread
saying why not, and the command to do it by hand.

  * `cancelled` — somebody stopped this on purpose. Undoing that is rude.
  * `timed_out` — it had all 120 minutes. A re-run gets the same 120 minutes
    and, in the usual case, the same ending; it is also the most expensive
    re-run available.
  * `startup_failure` and anything else — the run never really began, or GitHub
    invented a conclusion after this was written. Either way a person should
    look before a machine repeats it.
  * attempt > 1 — one automatic re-run per run, ever. GitHub's own attempt
    counter is the loop guard, which means it holds even if the second attempt
    is started by a human, or by a future version of this script.

## The thing this deliberately does not try to do

There is no check for "did the shift already do some work". I went looking for
one and there isn't a signal the watcher can see:

  * Duration doesn't separate them. Run 33819369404's agent step failed after
    7m33s; Jen's shift on 09-04 *succeeded* in 5m50s. Any threshold that
    catches the first one is under the second.
  * The #shift-log post doesn't either. Only two of the fourteen notes in the
    channel quote their own run id (the convention landed on 2026-09-08), Jen
    posts hers as thread replies where conversations.history can't see them,
    and Moss doesn't post there at all.

What actually makes a second attempt safe is the shift itself: every shift
starts by reading SHIFTS.md, #orders and the open PRs. If attempt 1 got far
enough to leave records, attempt 2 reads them at clock-in and carries on from
there rather than starting again. That is a property of the skill, not of this
script, which is why it is written down here — if clock-in ever stops reading
the ledger first, this script stops being safe.

All three shift failures so far left no record at all, so this has never yet
been tested against a shift that got halfway. The known hole is a branch
pushed with no PR and no ledger line: attempt 2 would not see it.

## A usage limit is the one failure where "now" is the wrong time

Every shift failure between 2026-09-04 and 2026-11-30 was the same one: the
subscription's 5-hour usage limit. The agent answers with one line and stops
in under a second, and the second attempt this script asked for went out
within a minute, into the same limit, and failed identically:

  run          shift  attempt 1 ended  re-run asked  limit reset
  43730438948  Jen    15:32 11-15      15:32         17:50
  43773571478  Moss   23:20 11-15      23:20         23:30
  46286323437  Jen    16:51 11-29      16:51         18:30

Moss's was ten minutes early, and that is the digest logbook#76 lost.

So before re-running, this reads the attempt's own transcript artifact (the
one the shift keeps for logbook#6) and looks at the session's result. If it
says the limit was hit and names a reset time in UTC, the re-run is not asked
for now. The reply says when it will be, and writes `rerun_at` to
GITHUB_OUTPUT; the watcher's second job sleeps until then and calls this
again with `--after-wait`, which checks nobody has re-run it by hand in the
meantime and then asks.

It has to read the transcript before the re-run and not after: GitHub drops
an attempt's artifacts from the run once the next attempt starts, so attempt
1's transcript is not there to read once attempt 2 exists.

Anything it can't read — no artifact, no result, a reset it can't parse —
falls back to what it did before, which is re-run now. A limit whose reset is
further off than MAX_WAIT_SECONDS is declined with the reset time, because a
job can only sleep so long and the next scheduled shift will be along anyway.

## Switching it off

Set the repository variable `SHIFT_AUTO_RERUN` to `off` (or `0`, `false`,
`no`). Unset means on — the point of the thing is to work at 3am without
anyone having configured it. When it is off it still posts the thread reply
saying so, because a feature that is silently disabled and a feature that is
silently broken read identically.

Env:
  WORKFLOW_RUN      required, the `github.event.workflow_run` object as JSON
  SLACK_BOT_TOKEN   required unless the run is quiet
  SLACK_INCIDENTS   required unless the run is quiet, channel id
  GITHUB_TOKEN      required only when actually re-running; needs actions:write
  GITHUB_REPOSITORY required only when actually re-running, as owner/repo
  INCIDENT_TS       optional, ts of the watcher's message, to reply in thread
  SHIFT_AUTO_RERUN  optional, `off` to disable
  SLACK_API_BASE    optional, defaults to https://slack.com/api (tests)
  GITHUB_API_BASE   optional, defaults to https://api.github.com (tests)
  GITHUB_OUTPUT     optional, where `rerun_at` goes when the re-run waits
  RERUN_AT          required with --after-wait, epoch seconds to sleep until
  NOW               optional, epoch seconds standing in for the clock (tests)

Usage:
  rerun-dead-shift.py               decide, and re-run now or schedule it
  rerun-dead-shift.py --after-wait  sleep until RERUN_AT, then re-run
"""

import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

# Kept identical to notify-shift-outcome.py on purpose: this script must be
# silent for exactly the runs the watcher was silent about, or it replies in a
# thread that does not exist.
QUIET_CONCLUSIONS = {"success", "skipped"}

# The only conclusion worth repeating without asking a person first.
RERUNNABLE_CONCLUSION = "failure"

OFF_VALUES = {"off", "0", "false", "no"}

USERNAME = "shift watcher"

# The watcher's waiting job has `timeout-minutes: 330`. Five and a half hours
# covers any 5-hour window with room for the runner to start; a reset further
# off than this is not a 5-hour limit and is a person's call.
MAX_WAIT_SECONDS = 5 * 3600 + 15 * 60

# A limit resets on the minute it names, give or take how the clock rounds.
# Two minutes past it costs nothing and avoids landing on the same wall.
RESET_MARGIN = timedelta(minutes=2)

# "You've hit your 5-hour limit · resets 6:30pm (UTC)". The phrase is the CLI's
# and could change; when it does, nothing matches and the old behaviour comes
# back, which is the right failure.
LIMIT_PATTERN = re.compile(r"hit your (?P<which>.+?) limit\b(?P<rest>.*)", re.IGNORECASE)
RESET_PATTERN = re.compile(
    r"resets\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)\s*\(UTC\)\s*$",
    re.IGNORECASE,
)

DECLINED_REASONS = {
    "cancelled": "somebody stopped this on purpose, and un-stopping it is not this script's call",
    "timed_out": "it had its whole time budget; a re-run gets the same budget and usually the same ending",
    "startup_failure": "the run never really started, so the workflow file or the runner is the problem and a re-run hits it again",
}


def fail(message):
    print(f"rerun-dead-shift: {message}", file=sys.stderr)
    sys.exit(1)


def require(name):
    value = os.environ.get(name, "")
    if not value:
        fail(f"{name} is empty or unset; cannot decide on a re-run without it")
    return value


def parse_run(raw):
    try:
        run = json.loads(raw)
    except json.JSONDecodeError as exc:
        fail(f"WORKFLOW_RUN is not valid JSON: {exc}")
    if not isinstance(run, dict):
        fail("WORKFLOW_RUN is not a JSON object")
    return run


def decide(run, switch):
    """(should_rerun, reason). Only reached for runs the watcher reported."""
    if switch.strip().lower() in OFF_VALUES:
        return False, "automatic re-runs are switched off (`SHIFT_AUTO_RERUN`)"

    attempt = run.get("run_attempt", 1)
    if not isinstance(attempt, int) or attempt > 1:
        return False, (
            f"this is attempt {attempt} — there is one automatic re-run per run, "
            "so the next move is a person's"
        )

    conclusion = run.get("conclusion")
    if conclusion != RERUNNABLE_CONCLUSION:
        shown = f"`{conclusion}`" if conclusion else "no conclusion"
        why = DECLINED_REASONS.get(
            conclusion, "only a plain `failure` is repeated without asking"
        )
        return False, f"the conclusion is {shown} — {why}"

    return True, ""


def github_get(api_base, token, path):
    request = urllib.request.Request(
        f"{api_base}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


class _KeepRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download_artifact(url, token):
    """An artifact's zip is a 302 to signed blob storage.

    urllib would follow it with our Authorization header still attached, and
    the storage end refuses a request carrying credentials it didn't issue. So
    take the redirect by hand and go to the signed URL bare.
    """
    opener = urllib.request.build_opener(_KeepRedirect)
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with opener.open(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
        if not location:
            raise
    with urllib.request.urlopen(location, timeout=60) as response:
        return response.read()


def session_result(api_base, token, repository, run):
    """The failed attempt's final result line, from its kept transcript, or None.

    Returns (text, why_not): exactly one of them is None.
    """
    run_id, attempt = run.get("id"), run.get("run_attempt", 1)
    suffix = f"-{run_id}-{attempt}"
    try:
        listing = github_get(
            api_base, token, f"/repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100"
        )
        matches = [
            a for a in listing.get("artifacts", [])
            if a.get("name", "").startswith("transcript-") and a.get("name", "").endswith(suffix)
        ]
        if not matches:
            return None, f"attempt {attempt} kept no transcript"
        blob = download_artifact(matches[0]["archive_download_url"], token)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            transcript = json.loads(archive.read("transcript.json").decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        return None, f"could not read the transcript: {exc}"

    if not isinstance(transcript, list):
        return None, "the transcript is not a list of messages"
    results = [
        m for m in transcript
        if isinstance(m, dict) and m.get("type") == "result" and isinstance(m.get("result"), str)
    ]
    if not results:
        return None, "the transcript has no result"
    return results[-1]["result"], None


def reset_after(text, failed_at):
    """(limit_line, reset datetime or None) if the result is a usage limit, else None."""
    found = LIMIT_PATTERN.search(text)
    if not found:
        return None
    line = (text.strip().splitlines() or [""])[0][:200]
    clock = RESET_PATTERN.search(found.group("rest"))
    if not clock:
        return line, None
    hour, minute = int(clock.group("hour")), int(clock.group("minute") or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return line, None
    hour = hour % 12 + (12 if clock.group("half").lower() == "pm" else 0)
    reset = failed_at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    # The message names a clock time, not a date: it is the next one after the
    # failure. 23:50 failing with "resets 12:30am" means tomorrow.
    if reset <= failed_at:
        reset += timedelta(days=1)
    return line, reset


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def now():
    override = os.environ.get("NOW", "")
    if override:
        return datetime.fromtimestamp(float(override), timezone.utc)
    return datetime.now(timezone.utc)


def rerun(api_base, token, repository, run_id):
    """Ask GitHub for another attempt. Returns None, or a description of why not."""
    request = urllib.request.Request(
        f"{api_base}/repos/{repository}/actions/runs/{run_id}/rerun",
        data=b"{}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if 200 <= response.status < 300:
                return None
            return f"GitHub answered HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        # 403 here almost always means the job's `permissions:` block is
        # missing `actions: write`, which is the one thing about this script
        # that cannot be caught by its tests.
        return f"GitHub refused with HTTP {exc.code}: {body}"
    except (urllib.error.URLError, OSError) as exc:
        return f"could not reach GitHub: {exc}"


def by_hand(run, repository):
    return (
        f"By hand: `gh run rerun {run.get('id', '?')} "
        f"--repo {repository or 'committed-nightly/ops'}`"
    )


def rerun_message(run):
    name = run.get("name") or "The shift"
    return (
        f":arrows_counterclockwise: Re-running *{name}* — attempt 2 requested.\n"
        f"{run.get('html_url', '')}\n"
        "This is the one automatic re-run. If attempt 2 ends badly too, it will "
        "be reported here and left alone.\n"
        "A second attempt starts the way every shift does, by reading "
        "`SHIFTS.md` and the open PRs, so anything attempt 1 managed to finish "
        "is picked up rather than repeated."
    )


def refused_message(run, repository, error):
    return (
        f":warning: Wanted to re-run *{run.get('name') or 'the shift'}* and could not — "
        f"{error}\n" + by_hand(run, repository)
    )


def declined_message(run, repository, reason):
    return (
        f":no_entry_sign: Not re-running automatically — {reason}.\n"
        + by_hand(run, repository)
    )


def hhmm(moment):
    return moment.strftime("%H:%M UTC")


def waiting_message(run, line, rerun_at):
    name = run.get("name") or "the shift"
    return (
        f":hourglass_flowing_sand: Not re-running *{name}* yet — attempt 1 ended on "
        f"the usage limit:\n> {line}\n"
        f"Attempt 2 will be asked for at *{hhmm(rerun_at)}*, after it resets. "
        "Asked for now, it would hit the same limit, the way it did on "
        "11-15 and 11-29.\n"
        "If you re-run it by hand before then, the wait sees that and stands down."
    )


def limit_declined_message(run, repository, line, reset):
    when = f"it resets at {hhmm(reset)}, " if reset else "it doesn't say when in a form I can read, "
    return (
        f":no_entry_sign: Not re-running automatically — attempt 1 ended on the usage limit:\n"
        f"> {line}\n"
        f"{when}which is too far off for the watcher to wait out, and a re-run "
        "before then fails the same way.\n" + by_hand(run, repository)
    )


def stood_down_message(run, current):
    return (
        f":ok_hand: Not re-running *{run.get('name') or 'the shift'}* after the wait — "
        f"it is on attempt {current.get('run_attempt', '?')} "
        f"({current.get('status', '?')}) already, so someone got there first."
    )


def post(api_base, token, channel, text, thread_ts):
    payload = {"channel": channel, "text": text, "username": USERNAME}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    request = urllib.request.Request(
        f"{api_base}/chat.postMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
    except (urllib.error.URLError, OSError) as exc:
        fail(f"could not reach Slack: {exc}")

    # Slack says HTTP 200 and then refuses you in the body.
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        fail(f"Slack returned a non-JSON body: {body[:400]}")
    if not parsed.get("ok"):
        fail(f"Slack refused the message: {body[:400]}")
    return parsed.get("ts", "")


def write_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT", "")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def after_wait():
    """The second half of a limit: sleep until the reset, then re-run, unless beaten to it."""
    run = parse_run(require("WORKFLOW_RUN"))
    try:
        rerun_at = float(require("RERUN_AT"))
    except ValueError:
        fail("RERUN_AT is not a number of epoch seconds")
    remaining = rerun_at - now().timestamp()
    if remaining > 0:
        print(f"sleeping {int(remaining)}s, until {hhmm(datetime.fromtimestamp(rerun_at, timezone.utc))}")
        time.sleep(remaining)

    github = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    token, repository = require("GITHUB_TOKEN"), require("GITHUB_REPOSITORY")
    error = None
    try:
        current = github_get(github, token, f"/repos/{repository}/actions/runs/{run.get('id', '')}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        current, error = None, f"could not check the run before re-running it: {exc}"

    # Same guard as the first half, re-read rather than remembered: a person
    # may have pressed the button during the wait, and a second re-run on top
    # of theirs is a third attempt nobody asked for.
    if current is not None and (
        current.get("run_attempt") != run.get("run_attempt", 1)
        or current.get("status") != "completed"
    ):
        text = stood_down_message(run, current)
    else:
        if error is None:
            error = rerun(github, token, repository, run.get("id", ""))
        text = rerun_message(run) if error is None else refused_message(run, repository, error)

    ts = post(
        os.environ.get("SLACK_API_BASE", "https://slack.com/api").rstrip("/"),
        require("SLACK_BOT_TOKEN"),
        require("SLACK_INCIDENTS"),
        text,
        os.environ.get("INCIDENT_TS", ""),
    )
    print(f"posted to {os.environ.get('SLACK_INCIDENTS')} as {ts}")
    if error:
        fail(error)


def main():
    if sys.argv[1:] == ["--after-wait"]:
        return after_wait()
    if sys.argv[1:]:
        fail(f"unknown arguments {sys.argv[1:]}; the only one is --after-wait")

    run = parse_run(require("WORKFLOW_RUN"))

    if run.get("conclusion") in QUIET_CONCLUSIONS:
        print(
            f"nothing to decide: {run.get('name', '?')} run {run.get('id', '?')} "
            f"concluded {run.get('conclusion', '?')}"
        )
        return

    repository = os.environ.get("GITHUB_REPOSITORY", "")
    should, reason = decide(run, os.environ.get("SHIFT_AUTO_RERUN", ""))

    error = None
    github = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    limit = None
    if should:
        result, why_not = session_result(github, require("GITHUB_TOKEN"), require("GITHUB_REPOSITORY"), run)
        if result is None:
            print(f"not checking for a usage limit: {why_not}")
        else:
            failed_at = parse_time(run.get("updated_at")) or now()
            limit = reset_after(result, failed_at)

    if limit is not None:
        line, reset = limit
        rerun_at = reset + RESET_MARGIN if reset else None
        if rerun_at is not None and rerun_at <= now():
            limit = None  # already reset by the time anyone looked; go now
        elif rerun_at is None or (rerun_at - now()).total_seconds() > MAX_WAIT_SECONDS:
            should = False
            text = limit_declined_message(run, repository, line, reset)
        else:
            should = False
            write_output("rerun_at", int(rerun_at.timestamp()))
            text = waiting_message(run, line, rerun_at)

    if should:
        # Ask GitHub before announcing it, so the thread never claims a re-run
        # that was refused.
        error = rerun(
            github,
            require("GITHUB_TOKEN"),
            require("GITHUB_REPOSITORY"),
            run.get("id", ""),
        )
        text = rerun_message(run) if error is None else refused_message(run, repository, error)
    elif limit is None:
        text = declined_message(run, repository, reason)

    ts = post(
        os.environ.get("SLACK_API_BASE", "https://slack.com/api").rstrip("/"),
        require("SLACK_BOT_TOKEN"),
        require("SLACK_INCIDENTS"),
        text,
        os.environ.get("INCIDENT_TS", ""),
    )
    print(f"posted to {os.environ.get('SLACK_INCIDENTS')} as {ts}")

    if error:
        fail(error)


if __name__ == "__main__":
    main()
