import json
import os
import pathlib
import subprocess
import tempfile
import unittest

HWS = pathlib.Path(__file__).resolve().parent.parent / "dot_local" / "bin" / "executable_hws"

CURRENT_WORKSPACE = "w0"
CURRENT_TAB = "w0:t1"

# The stub records each herdr call as a JSON line and answers the creation commands with
# the IDs the real CLI returns, so the test can follow which tab and pane each call hits.
# tab list reports as many tabs in the current workspace as HERDR_TABS holds, and agent
# start fails as an agent that never becomes ready does when HERDR_AGENT_FAILS is set.
HERDR_STUB = """#!/bin/bash
jq -cn '$ARGS.positional' --args -- "$@" >>"$HERDR_LOG"
created() {
  jq -cn --arg n "$1" '{result: {workspace: {workspace_id: "w1"},
    tab: {tab_id: "w1:t\\($n)"}, root_pane: {pane_id: "w1:p\\($n)"}}}'
}
case "$1 $2" in
  "workspace create")
    created 1
    ;;
  "tab create")
    created "$(grep -c -E '^\\["(workspace|tab)","create"' "$HERDR_LOG")"
    ;;
  "tab list")
    jq -cn --argjson n "$(cat "$HERDR_TABS")" \\
      '{result: {tabs: [range($n) | {tab_id: "w0:t\\(. + 1)"}]}}'
    ;;
  "agent start")
    if [ -n "${HERDR_AGENT_FAILS:-}" ]; then
      echo '{"error":{"code":"agent_not_ready"}}' >&2
      exit 1
    fi
    echo '{"result":{}}'
    ;;
  *)
    echo '{"result":{}}'
    ;;
esac
"""

HUNK_STUB = """#!/bin/bash
cat "$HUNK_SESSIONS"
"""

# Logged into the same file as herdr so the order shows claude runs after the tabs exist
CLAUDE_STUB = """#!/bin/bash
jq -cn '["claude"] + $ARGS.positional' --args -- "$@" >>"$HERDR_LOG"
"""


def git(env, repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True)


def new_tab(workspace, cwd, label):
    return ["tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus"]


class HwsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        for name, body in (("herdr", HERDR_STUB), ("hunk", HUNK_STUB), ("claude", CLAUDE_STUB)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.log = self.home / "herdr.log"
        self.tabs = self.home / "tabs"
        self.tabs.write_text("1")
        self.sessions = self.home / "sessions.json"
        self.sessions.write_text('{"sessions":[]}')
        # The user's own git settings must not leak into the repositories.
        self.env = {key: value for key, value in os.environ.items() if key != "XDG_CONFIG_HOME"}
        self.env.update(
            HOME=str(self.home),
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            HERDR_ENV="1",
            HERDR_WORKSPACE_ID=CURRENT_WORKSPACE,
            HERDR_TAB_ID=CURRENT_TAB,
            HERDR_LOG=str(self.log),
            HERDR_TABS=str(self.tabs),
            HUNK_SESSIONS=str(self.sessions),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        self.upstream = self.home / "upstream.git"
        git(self.env, self.home, "init", "-q", "--bare", str(self.upstream))
        self.tracking_repo = self.home / "tracking"
        self.make_repo(self.tracking_repo)
        git(self.env, self.tracking_repo, "remote", "add", "origin", str(self.upstream))
        git(self.env, self.tracking_repo, "push", "-q", "-u", "origin", "HEAD")
        self.local_repo = self.home / "local"
        self.make_repo(self.local_repo)

    def make_repo(self, path):
        path.mkdir()
        git(self.env, path, "init", "-q")
        git(self.env, path, "commit", "-q", "--allow-empty", "-m", "Start")

    def run_hws(self, *args, cwd):
        return subprocess.run(
            ["bash", str(HWS), *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def created_tab_labels(self):
        return [
            call[call.index("--label") + 1]
            for call in self.calls()
            if call[:2] == ["tab", "create"]
        ]

    def test_sets_up_the_current_workspace_when_it_has_only_this_tab(self):
        result = self.run_hws(cwd=self.tracking_repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        repo = str(self.tracking_repo)
        self.assertEqual(
            self.calls(),
            [
                ["tab", "list", "--workspace", CURRENT_WORKSPACE],
                ["tab", "rename", CURRENT_TAB, "claude"],
                new_tab(CURRENT_WORKSPACE, repo, "hunk"),
                ["pane", "run", "w1:p1", "hunk diff '@{u}' --watch"],
                new_tab(CURRENT_WORKSPACE, repo, "shell"),
                ["claude"],
            ],
        )

    def test_opens_a_new_workspace_when_the_current_one_has_other_tabs(self):
        self.tabs.write_text("2")

        result = self.run_hws(cwd=self.tracking_repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        repo = str(self.tracking_repo)
        self.assertEqual(
            self.calls(),
            [
                ["tab", "list", "--workspace", CURRENT_WORKSPACE],
                ["workspace", "create", "--cwd", repo, "--focus"],
                ["tab", "rename", "w1:t1", "claude"],
                ["pane", "run", "w1:p1", "claude"],
                new_tab("w1", repo, "hunk"),
                ["pane", "run", "w1:p2", "hunk diff '@{u}' --watch"],
                new_tab("w1", repo, "shell"),
            ],
        )

    def test_opens_a_new_workspace_for_the_directory_given_as_argument(self):
        result = self.run_hws(str(self.tracking_repo), cwd=self.home)

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(
            calls[0], ["workspace", "create", "--cwd", str(self.tracking_repo), "--focus"]
        )
        self.assertNotIn(["claude"], calls)

    def test_rejects_running_outside_herdr(self):
        del self.env["HERDR_ENV"]

        result = self.run_hws(cwd=self.tracking_repo)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("herdr", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_diffs_against_head_without_upstream(self):
        result = self.run_hws(cwd=self.local_repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["pane", "run", "w1:p1", "hunk diff 'HEAD' --watch"], self.calls())

    def test_skips_hunk_tab_when_a_session_watches_the_repository(self):
        self.sessions.write_text(json.dumps({"sessions": [{"repoRoot": str(self.tracking_repo)}]}))

        result = self.run_hws(cwd=self.tracking_repo)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.created_tab_labels(), ["shell"])
        self.assertFalse(
            any(call[:2] == ["pane", "run"] and "hunk" in call[3] for call in self.calls())
        )

    def test_skips_hunk_tab_outside_a_git_repository(self):
        plain_dir = self.home / "plain"
        plain_dir.mkdir()

        result = self.run_hws(cwd=plain_dir)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.created_tab_labels(), ["shell"])

    def test_rejects_a_missing_directory(self):
        result = self.run_hws(str(self.home / "missing"), cwd=self.home)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a directory", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_starts_a_named_agent_in_a_new_workspace_after_the_side_tabs(self):
        # Even with only this tab open, the current workspace belongs to the orchestrating
        # session, so --agent never takes it over and never moves the focus.
        result = self.run_hws("--agent", "tracking", str(self.tracking_repo), cwd=self.home)

        self.assertEqual(result.returncode, 0, result.stderr)
        repo = str(self.tracking_repo)
        self.assertEqual(
            self.calls(),
            [
                ["workspace", "create", "--cwd", repo, "--no-focus"],
                ["tab", "rename", "w1:t1", "claude"],
                new_tab("w1", repo, "hunk"),
                ["pane", "run", "w1:p2", "hunk diff '@{u}' --watch"],
                new_tab("w1", repo, "shell"),
                [
                    "agent",
                    "start",
                    "tracking",
                    "--kind",
                    "claude",
                    "--pane",
                    "w1:p1",
                    "--",
                    "--name",
                    "tracking",
                ],
            ],
        )
        self.assertEqual(result.stdout, "w1\n")

    def test_prints_the_workspace_and_fails_when_the_agent_does_not_start(self):
        self.env["HERDR_AGENT_FAILS"] = "1"

        result = self.run_hws("--agent", "tracking", str(self.tracking_repo), cwd=self.home)

        self.assertNotEqual(result.returncode, 0)
        # The caller still needs the workspace to inspect the agent and close it later.
        self.assertEqual(result.stdout, "w1\n")
        self.assertIn("agent_not_ready", result.stderr)
        self.assertEqual(self.created_tab_labels(), ["hunk", "shell"])


if __name__ == "__main__":
    unittest.main()
