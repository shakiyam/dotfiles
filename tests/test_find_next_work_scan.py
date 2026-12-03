import json
import os
import pathlib
import subprocess
import tempfile
import unittest

SCAN = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "skills"
    / "find-next-work"
    / "executable_scan.sh"
)

# Stands in for gh: records each call, then either fails with the message in
# FAKE_GH_ERROR or prints the runs in FAKE_GH_RUNS, applying the --jq filter with the
# real jq so that the filter in scan.sh is what the tests exercise.
FAKE_GH = """#!/bin/bash
# %q keeps a call with a multi-line --jq filter on one line.
printf '%q ' "$@" >>"$FAKE_GH_LOG"
echo >>"$FAKE_GH_LOG"
if [[ -n "${FAKE_GH_ERROR:-}" ]]; then
  printf '%s\\nsecond line\\n' "$FAKE_GH_ERROR" >&2
  exit 1
fi
filter=.
while [[ $# -gt 0 ]]; do
  if [[ "$1" == --jq ]]; then
    filter=$2
  fi
  shift
done
jq -r "$filter" "$FAKE_GH_RUNS"
"""


def isolated_env(home, bin_dir):
    # The user's own git and XDG settings must not leak into the repositories.
    env = {key: value for key, value in os.environ.items() if key != "XDG_CONFIG_HOME"}
    env.update(
        HOME=str(home),
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return env


def git(env, cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def run(workflow, status, conclusion, run_id):
    return {
        "workflowName": workflow,
        "status": status,
        "conclusion": conclusion,
        "databaseId": run_id,
    }


class FindNextWorkScanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        fake_gh = bin_dir / "gh"
        fake_gh.write_text(FAKE_GH)
        fake_gh.chmod(0o755)
        self.gh_log = self.home / "gh.log"
        self.gh_log.touch()
        self.runs_file = self.home / "runs.json"
        self.env = isolated_env(self.home, bin_dir)
        self.env.update(FAKE_GH_LOG=str(self.gh_log), FAKE_GH_RUNS=str(self.runs_file))
        self.root = self.home / "repos"
        self.root.mkdir()

    def make_repo(self, name, with_workflows):
        # A clone of a bare remote gives the branch an upstream and origin/HEAD, so the
        # repository is clean apart from what each test sets up.
        remote = self.home / "remotes" / f"{name}.git"
        seed = self.home / "seeds" / name
        seed.mkdir(parents=True)
        if with_workflows:
            (seed / ".github" / "workflows").mkdir(parents=True)
            (seed / ".github" / "workflows" / "ci.yml").write_text("name: CI\n")
        else:
            (seed / "README.md").write_text("readme\n")
        git(self.env, seed, "init", "-q", "-b", "main")
        git(self.env, seed, "add", ".")
        git(self.env, seed, "commit", "-q", "-m", "Initial commit")
        git(self.env, self.home, "clone", "-q", "--bare", str(seed), str(remote))
        repo = self.root / name
        git(self.env, self.home, "clone", "-q", str(remote), str(repo))
        return repo

    def set_runs(self, *runs):
        self.runs_file.write_text(json.dumps(list(runs)))

    def scan(self):
        result = subprocess.run(
            ["bash", str(SCAN), str(self.root)],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return [line.split("\t") for line in result.stdout.splitlines()]

    def gh_calls(self):
        return self.gh_log.read_text().splitlines()

    def test_reports_only_workflows_whose_latest_completed_run_failed(self):
        repo = self.make_repo("project", with_workflows=True)
        # gh lists the newest run first.
        self.set_runs(
            run("Check for updates", "completed", "failure", 30),
            run("CI", "completed", "success", 20),
            run("Check for updates", "completed", "success", 10),
            run("CI", "completed", "failure", 5),
        )
        self.assertEqual(
            self.scan(), [[str(repo), "workflow-failed", "30 failure Check for updates"]]
        )
        self.assertEqual(len(self.gh_calls()), 1)
        self.assertIn("--branch main", self.gh_calls()[0])

    def test_judges_by_the_completed_run_before_one_in_progress(self):
        repo = self.make_repo("project", with_workflows=True)
        self.set_runs(
            run("CI", "in_progress", "", 40),
            run("CI", "completed", "timed_out", 30),
        )
        self.assertEqual(self.scan(), [[str(repo), "workflow-failed", "30 timed_out CI"]])

    def test_reports_the_first_line_of_a_gh_failure_as_unknown(self):
        repo = self.make_repo("project", with_workflows=True)
        self.env["FAKE_GH_ERROR"] = "HTTP 403: Resource not accessible"
        self.assertEqual(
            self.scan(), [[str(repo), "workflow-unknown", "HTTP 403: Resource not accessible"]]
        )

    def test_skips_gh_for_a_repository_without_workflows(self):
        repo = self.make_repo("project", with_workflows=False)
        self.assertEqual(self.scan(), [[str(repo), "clean"]])
        self.assertEqual(self.gh_calls(), [])


if __name__ == "__main__":
    unittest.main()
