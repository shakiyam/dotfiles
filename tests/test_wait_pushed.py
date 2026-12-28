import contextlib
import json
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

SKILLS = pathlib.Path(__file__).resolve().parent.parent / "dot_claude" / "skills"

WORKSPACE = "w1"
PANE = "w1:p1"
# Long enough for a busy host; a passing test never waits for it.
TIMEOUT = 60

# Answers the read-only queries with the JSON the real CLI returns, and fails on anything
# else so that a call that changes herdr is caught. Each "pane list" is logged, which shows
# that the wait went through another round.
HERDR_STUB = """#!/bin/bash
case "$1 $2" in
  "pane list")
    echo round >>"$HERDR_ROUNDS"
    cat "$HERDR_PANES"
    ;;
  "pane process-info")
    cat "$HERDR_PROCESS"
    ;;
  *)
    echo "unexpected herdr call: $*" >&2
    exit 1
    ;;
esac
"""


class WaitPushedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "herdr").write_text(HERDR_STUB)
        (bin_dir / "herdr").chmod(0o755)
        # The script finds check.sh by its installed name, which differs from the name here.
        for skill, name in (
            ("orchestrate-repos", "wait-pushed.sh"),
            ("close-workspaces", "check.sh"),
        ):
            (self.home / "skills" / skill).mkdir(parents=True)
            shutil.copy(SKILLS / skill / f"executable_{name}", self.home / "skills" / skill / name)
        self.script = self.home / "skills" / "orchestrate-repos" / "wait-pushed.sh"
        self.rounds = self.home / "rounds"
        self.rounds.touch()
        # The user's own git settings must not leak into the repositories.
        self.env = {key: value for key, value in os.environ.items() if key != "XDG_CONFIG_HOME"}
        self.env.update(
            HOME=str(self.home),
            PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="test",
            GIT_COMMITTER_EMAIL="test@example.com",
            HERDR_ENV="1",
            HERDR_WORKSPACE_ID="w0",
            HERDR_PANE_ID="w0:p1",
            HERDR_PANES=str(self.home / "panes.json"),
            HERDR_PROCESS=str(self.home / "process.json"),
            HERDR_ROUNDS=str(self.rounds),
            WAIT_PUSHED_INTERVAL="0.1",
            WAIT_PUSHED_GRACE=str(TIMEOUT * 10),
        )
        remote = self.home / "remote.git"
        self.repo = self.home / "repo"
        self.git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.home)
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.home)
        self.git("remote", "add", "origin", str(remote))
        self.commit()
        self.git("push", "-q", "-u", "origin", "main")
        self.base = self.head()
        (self.home / "process.json").write_text(
            json.dumps(
                {
                    "result": {
                        "process_info": {
                            "shell_pid": 100,
                            "foreground_process_group_id": 200,
                            "foreground_processes": [
                                {"pid": 200, "name": "claude", "cmdline": "claude"}
                            ],
                        }
                    }
                }
            )
        )
        self.set_workspaces(WORKSPACE)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self):
        self.git("commit", "-q", "--allow-empty", "-m", "Change")

    def head(self):
        return self.git("rev-parse", "HEAD")

    def set_workspaces(self, *workspaces):
        panes = [
            {
                "workspace_id": workspace,
                "pane_id": f"{workspace}:p1",
                "cwd": str(self.repo),
                "foreground_cwd": str(self.repo),
                "agent": "claude",
                "agent_status": "idle",
            }
            for workspace in workspaces
        ]
        # Replaced in one step so that a running wait never reads a half-written file.
        new = self.home / "panes.new"
        new.write_text(json.dumps({"result": {"panes": panes}}))
        new.replace(self.env["HERDR_PANES"])

    def start(self):
        process = subprocess.Popen(
            ["bash", str(self.script), WORKSPACE, str(self.repo), self.base],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def finish(self, process):
        stdout, stderr = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, 0, stderr)
        return [line.split("\t") for line in stdout.splitlines()]

    def assert_keeps_waiting(self, process):
        # The round under way may have started before the latest change, and check.sh logs a
        # line of its own, so three more lines show that a whole round saw the change without
        # ending the wait.
        target = len(self.rounds.read_text().splitlines()) + 3
        deadline = time.monotonic() + TIMEOUT
        while len(self.rounds.read_text().splitlines()) < target:
            self.assertIsNone(process.poll(), "the wait ended")
            self.assertLess(time.monotonic(), deadline, "the wait makes no progress")
            time.sleep(0.05)

    def test_waits_through_the_commit_until_the_push(self):
        process = self.start()
        self.assert_keeps_waiting(process)
        self.commit()
        self.assert_keeps_waiting(process)
        self.git("push", "-q")
        self.assertEqual(self.finish(process), [["ready", WORKSPACE, self.head()]])

    def test_ends_at_once_for_a_push_made_before_the_wait(self):
        self.commit()
        self.git("push", "-q")
        self.assertEqual(self.finish(self.start()), [["ready", WORKSPACE, self.head()]])

    def test_waits_for_unfinished_work_to_clear_after_the_push(self):
        self.commit()
        self.git("push", "-q")
        unfinished = self.repo / "unfinished"
        unfinished.touch()
        process = self.start()
        self.assert_keeps_waiting(process)
        unfinished.unlink()
        self.assertEqual(self.finish(process), [["ready", WORKSPACE, self.head()]])

    def test_reports_why_the_workspace_stays_after_the_grace_period(self):
        self.commit()
        self.git("push", "-q")
        (self.repo / "unfinished").touch()
        self.env["WAIT_PUSHED_GRACE"] = "0"
        self.assertEqual(
            self.finish(self.start()),
            [
                ["kept", WORKSPACE, self.head()],
                [WORKSPACE, "agent", f"{PANE} idle"],
                [WORKSPACE, "uncommitted", f"{self.repo} 1"],
            ],
        )

    def test_ends_when_the_workspace_is_gone(self):
        process = self.start()
        self.assert_keeps_waiting(process)
        self.set_workspaces("w2")
        self.assertEqual(self.finish(process), [["gone", WORKSPACE]])

    def test_fails_when_herdr_fails(self):
        pathlib.Path(self.env["HERDR_PANES"]).unlink()
        process = self.start()
        _, stderr = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, 1)
        self.assertIn("herdr", stderr)

    def test_fails_when_the_output_of_herdr_is_unreadable(self):
        # An empty object has no list of panes, so it must not pass for a missing workspace.
        pathlib.Path(self.env["HERDR_PANES"]).write_text("{}")
        process = self.start()
        stdout, stderr = process.communicate(timeout=TIMEOUT)
        self.assertEqual((process.returncode, stdout), (1, ""))
        self.assertIn("cannot read", stderr)

    def test_ends_with_the_claude_process_that_started_it(self):
        # A shell run through a link named claude stands in for Claude Code, because the
        # script looks for an ancestor of that name.
        claude = self.home / "bin" / "claude"
        claude.symlink_to(shutil.which("bash"))
        status = self.home / "status"
        errors = self.home / "errors"
        # A separate bash records the result, because a subshell would also be named claude.
        record = 'bash "$@" 2>"$ERRORS"; echo $? >"$STATUS.new"; mv "$STATUS.new" "$STATUS"'
        owner = subprocess.Popen(
            [
                str(claude),
                "-c",
                'bash -c "$RECORD" record "$@" & wait',
                "claude",
                str(self.script),
                WORKSPACE,
                str(self.repo),
                self.base,
            ],
            env={**self.env, "RECORD": record, "STATUS": str(status), "ERRORS": str(errors)},
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(self.kill_group, owner.pid)
        self.assert_keeps_waiting(owner)
        owner.kill()
        owner.wait()
        deadline = time.monotonic() + TIMEOUT
        while not status.exists():
            self.assertLess(time.monotonic(), deadline, "the wait outlived its owner")
            time.sleep(0.05)
        self.assertEqual(status.read_text(), "1\n")
        self.assertIn(f"Claude Code process {owner.pid}", errors.read_text())

    @staticmethod
    def kill_group(group):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
