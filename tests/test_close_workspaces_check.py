import json
import os
import pathlib
import subprocess
import tempfile
import unittest

CHECK = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "skills"
    / "close-workspaces"
    / "executable_check.sh"
)

OWN_WORKSPACE = "w0"
OWN_PANE = "w0:p1"
OTHER_WORKSPACE = "w1"
SHELL_PID = 100
COMMAND_PID = 200

# Answers the read-only queries with the JSON the real CLI returns, from the files the
# test writes, and fails on anything else so that a call that changes herdr is caught.
HERDR_STUB = """#!/bin/bash
case "$1 $2" in
  "pane list")
    cat "$HERDR_PANES"
    ;;
  "pane process-info")
    jq -e --arg pane "$4" '.[$pane]' "$HERDR_PROCESSES"
    ;;
  *)
    echo "unexpected herdr call: $*" >&2
    exit 1
    ;;
esac
"""


def git(env, cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


class CloseWorkspacesCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "herdr").write_text(HERDR_STUB)
        (bin_dir / "herdr").chmod(0o755)
        self.panes = []
        self.processes = {}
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
            HERDR_WORKSPACE_ID=OWN_WORKSPACE,
            HERDR_PANE_ID=OWN_PANE,
            HERDR_PANES=str(self.home / "panes.json"),
            HERDR_PROCESSES=str(self.home / "processes.json"),
        )
        self.pushed_repo = self.make_pushed_repo("pushed")

    def make_pushed_repo(self, name):
        # A clone of a bare remote starts with every commit on the remote.
        remote = self.home / "remotes" / f"{name}.git"
        seed = self.home / "seeds" / name
        seed.mkdir(parents=True)
        (seed / "README.md").write_text("readme\n")
        git(self.env, seed, "init", "-q", "-b", "main")
        git(self.env, seed, "add", ".")
        git(self.env, seed, "commit", "-q", "-m", "Initial commit")
        git(self.env, self.home, "clone", "-q", "--bare", str(seed), str(remote))
        repo = self.home / "repos" / name
        git(self.env, self.home, "clone", "-q", str(remote), str(repo))
        return repo

    def add_pane(self, workspace, pane, cwd, agent_status=None, command=None):
        """Add a pane at its shell prompt, or with an agent or a command in the foreground."""
        entry = {
            "workspace_id": workspace,
            "pane_id": pane,
            "cwd": str(cwd),
            "foreground_cwd": str(cwd),
            "agent_status": agent_status or "unknown",
        }
        if agent_status:
            entry["agent"] = "claude"
            command = command or "claude"
        self.panes.append(entry)
        leader = COMMAND_PID if command else SHELL_PID
        words = (command or "fish").split()
        self.processes[pane] = {
            "result": {
                "process_info": {
                    "pane_id": pane,
                    "shell_pid": SHELL_PID,
                    "foreground_process_group_id": leader,
                    "foreground_processes": [
                        {"pid": leader, "name": words[0], "cmdline": " ".join(words)}
                    ],
                }
            }
        }

    def run_check(self, *args):
        pathlib.Path(self.env["HERDR_PANES"]).write_text(
            json.dumps({"result": {"panes": self.panes}})
        )
        pathlib.Path(self.env["HERDR_PROCESSES"]).write_text(json.dumps(self.processes))
        return subprocess.run(
            ["bash", str(CHECK), *args], env=self.env, capture_output=True, text=True
        )

    def check(self, *args):
        result = self.run_check(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line.split("\t") for line in result.stdout.splitlines()]

    def test_clears_a_pushed_repository_with_a_finished_agent_a_hunk_tab_and_a_shell(self):
        for status in ("idle", "done"):
            with self.subTest(status=status):
                self.panes.clear()
                self.add_pane(OTHER_WORKSPACE, "w1:p1", self.pushed_repo, agent_status=status)
                self.add_pane(
                    OTHER_WORKSPACE, "w1:p2", self.pushed_repo, command="hunk diff @{u} --watch"
                )
                self.add_pane(OTHER_WORKSPACE, "w1:p3", self.pushed_repo)
                self.assertEqual(
                    self.check(), [["w1", "agent", f"w1:p1 {status}"], ["w1", "clear"]]
                )

    def test_checks_every_workspace_but_its_own_without_arguments(self):
        self.add_pane(OWN_WORKSPACE, OWN_PANE, self.pushed_repo, agent_status="working")
        self.add_pane("w1", "w1:p1", self.pushed_repo, agent_status="idle")
        self.add_pane("w2", "w2:p1", self.pushed_repo, agent_status="idle")
        self.assertEqual([line[0] for line in self.check() if line[1] == "clear"], ["w1", "w2"])
        self.assertNotIn(OWN_WORKSPACE, [line[0] for line in self.check()])

    def test_checks_only_the_workspaces_given_as_arguments(self):
        self.add_pane("w1", "w1:p1", self.pushed_repo, agent_status="idle")
        self.add_pane("w2", "w2:p1", self.pushed_repo, agent_status="idle")
        self.assertEqual(self.check("w2"), [["w2", "agent", "w2:p1 idle"], ["w2", "clear"]])

    def test_ignores_that_the_calling_agent_is_working_in_its_own_workspace(self):
        # The caller is always working while it runs the check, but another agent working
        # beside it still keeps the workspace.
        self.add_pane(OWN_WORKSPACE, OWN_PANE, self.pushed_repo, agent_status="working")
        self.assertEqual(self.check(OWN_WORKSPACE), [["w0", "clear"]])
        self.add_pane(OWN_WORKSPACE, "w0:p2", self.pushed_repo, agent_status="working")
        self.assertEqual(self.check(OWN_WORKSPACE), [["w0", "agent-not-ready", "w0:p2 working"]])

    def test_reports_uncommitted_changes_including_untracked_files(self):
        repo = self.make_pushed_repo("dirty")
        (repo / "README.md").write_text("changed\n")
        (repo / "TODO.md").write_text("untracked\n")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", repo, agent_status="idle")
        self.assertEqual(
            self.check(), [["w1", "agent", "w1:p1 idle"], ["w1", "uncommitted", f"{repo} 2"]]
        )

    def test_reports_stashes(self):
        repo = self.make_pushed_repo("stashed")
        (repo / "README.md").write_text("changed\n")
        git(self.env, repo, "stash")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", repo, agent_status="idle")
        self.assertEqual(
            self.check(), [["w1", "agent", "w1:p1 idle"], ["w1", "stash", f"{repo} 1"]]
        )

    def test_reports_commits_on_no_remote_from_any_branch_and_a_detached_head(self):
        repo = self.make_pushed_repo("unpushed")
        git(self.env, repo, "switch", "-q", "-c", "branch-without-upstream")
        git(self.env, repo, "commit", "-q", "--allow-empty", "-m", "On a branch")
        git(self.env, repo, "switch", "-q", "--detach", "main")
        git(self.env, repo, "commit", "-q", "--allow-empty", "-m", "On a detached HEAD")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", repo, agent_status="idle")
        self.assertEqual(
            self.check(), [["w1", "agent", "w1:p1 idle"], ["w1", "unpushed", f"{repo} 2"]]
        )

    def test_clears_a_repository_without_commits(self):
        repo = self.home / "repos" / "empty"
        repo.mkdir(parents=True, exist_ok=True)
        git(self.env, repo, "init", "-q")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", repo, agent_status="idle")
        self.assertEqual(self.check(), [["w1", "agent", "w1:p1 idle"], ["w1", "clear"]])

    def test_checks_the_repository_of_every_pane_once(self):
        # The second repository is only in a shell pane, and a subdirectory of it in a
        # third pane must not repeat it.
        repo = self.make_pushed_repo("beside")
        (repo / "sub").mkdir()
        (repo / "sub" / "untracked").write_text("untracked\n")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", self.pushed_repo, agent_status="idle")
        self.add_pane(OTHER_WORKSPACE, "w1:p2", repo)
        self.add_pane(OTHER_WORKSPACE, "w1:p3", repo / "sub")
        self.assertEqual(
            self.check(), [["w1", "agent", "w1:p1 idle"], ["w1", "uncommitted", f"{repo} 1"]]
        )

    def test_reports_every_agent_that_is_not_ready(self):
        self.add_pane(OTHER_WORKSPACE, "w1:p1", self.pushed_repo, agent_status="idle")
        for number, status in enumerate(("working", "blocked", "unknown"), start=2):
            self.add_pane(OTHER_WORKSPACE, f"w1:p{number}", self.pushed_repo, agent_status=status)
        self.assertEqual(
            self.check(),
            [
                ["w1", "agent", "w1:p1 idle"],
                ["w1", "agent-not-ready", "w1:p2 working"],
                ["w1", "agent-not-ready", "w1:p3 blocked"],
                ["w1", "agent-not-ready", "w1:p4 unknown"],
            ],
        )

    def test_reports_a_running_command_even_when_a_shell_runs_it(self):
        # A script shows up under the name of its shell, so the name alone would pass it
        # off as a prompt.
        self.add_pane(OTHER_WORKSPACE, "w1:p1", self.pushed_repo, agent_status="idle")
        self.add_pane(OTHER_WORKSPACE, "w1:p2", self.pushed_repo, command="bash build.sh")
        self.assertEqual(
            self.check(),
            [["w1", "agent", "w1:p1 idle"], ["w1", "command-running", "w1:p2 bash build.sh"]],
        )

    def test_notes_a_missing_agent_and_a_directory_outside_any_repository(self):
        outside = self.home / "outside"
        outside.mkdir()
        self.add_pane(OTHER_WORKSPACE, "w1:p1", outside)
        self.assertEqual(
            self.check(),
            [["w1", "no-agent"], ["w1", "not-a-repository", str(outside)], ["w1", "clear"]],
        )

    def test_does_not_clear_a_directory_git_cannot_check(self):
        # A directory deleted under its pane is not the same as one outside a repository.
        self.add_pane(OTHER_WORKSPACE, "w1:p1", self.home / "deleted", agent_status="idle")
        lines = self.check()
        self.assertEqual([line[1] for line in lines], ["agent", "check-failed"])
        self.assertIn(str(self.home / "deleted"), lines[1][2])

    def test_fails_without_clearing_a_repository_whose_status_cannot_be_read(self):
        repo = self.make_pushed_repo("broken")
        (repo / ".git" / "index").write_text("not an index\n")
        self.add_pane(OTHER_WORKSPACE, "w1:p1", repo, agent_status="idle")
        result = self.run_check()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("clear", result.stdout)

    def test_fails_for_an_unknown_workspace(self):
        self.add_pane(OTHER_WORKSPACE, "w1:p1", self.pushed_repo, agent_status="idle")
        result = self.run_check("w9")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("w9", result.stderr)

    def test_fails_outside_herdr(self):
        del self.env["HERDR_ENV"]
        result = self.run_check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not inside herdr", result.stderr)


if __name__ == "__main__":
    unittest.main()
