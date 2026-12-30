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
# FAKE_GH_RUN_ERROR or FAKE_GH_API_ERROR, or prints the runs in FAKE_GH_RUNS for
# "gh run" and the response in FAKE_GH_API for "gh api", applying the --jq filter with
# the real jq so that the filters in scan.sh are what the tests exercise.
FAKE_GH = """#!/bin/bash
# %q keeps a call with a multi-line --jq filter on one line.
printf '%q ' "$@" >>"$FAKE_GH_LOG"
echo >>"$FAKE_GH_LOG"
if [[ "$1" == api ]]; then
  error=${FAKE_GH_API_ERROR:-}
  response=$FAKE_GH_API
else
  error=${FAKE_GH_RUN_ERROR:-}
  response=$FAKE_GH_RUNS
fi
if [[ -n "$error" ]]; then
  printf '%s\\nsecond line\\n' "$error" >&2
  exit 1
fi
filter=.
while [[ $# -gt 0 ]]; do
  if [[ "$1" == --jq ]]; then
    filter=$2
  fi
  shift
done
jq -r "$filter" "$response"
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


ME = "owner"
OPENED = "2026-01-01T00:00:00Z"
SPOKEN = "2026-01-02T00:00:00Z"
AFTER_SPOKEN = "2026-01-03T00:00:00Z"


def issue(number, author, title="Title", last_comment_by=None, participants=1):
    comments = [{"author": {"login": last_comment_by}}] if last_comment_by else []
    return {
        "number": number,
        "title": title,
        "author": {"login": author},
        "participants": {"totalCount": participants},
        "comments": {"nodes": comments},
    }


def pull_request(
    number, author, spoken=None, committed_at=OPENED, committer=None, draft=False, participants=1
):
    return {
        "number": number,
        "title": "Title",
        "isDraft": draft,
        "createdAt": OPENED,
        "author": {"login": author},
        "participants": {"totalCount": participants},
        "timelineItems": {"nodes": [spoken] if spoken else []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "committedDate": committed_at,
                        "author": {"user": {"login": committer} if committer else None},
                    }
                }
            ]
        },
    }


def comment(author):
    return {"author": {"login": author}, "createdAt": SPOKEN}


def review(author):
    return {"author": {"login": author}, "submittedAt": SPOKEN}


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
        self.api_file = self.home / "api.json"
        self.env.update(
            FAKE_GH_LOG=str(self.gh_log),
            FAKE_GH_RUNS=str(self.runs_file),
            FAKE_GH_API=str(self.api_file),
        )
        self.set_open()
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

    def set_open(self, issues=(), pull_requests=(), issue_total=None, pull_request_total=None):
        def connection(nodes, total):
            return {"totalCount": len(nodes) if total is None else total, "nodes": list(nodes)}

        self.api_file.write_text(
            json.dumps(
                {
                    "data": {
                        "viewer": {"login": ME},
                        "repository": {
                            "issues": connection(issues, issue_total),
                            "pullRequests": connection(pull_requests, pull_request_total),
                        },
                    }
                }
            )
        )

    def scan(self):
        result = subprocess.run(
            ["bash", str(SCAN), str(self.root)],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return [line.split("\t") for line in result.stdout.splitlines()]

    def gh_calls(self, command):
        calls = self.gh_log.read_text().splitlines()
        return [call for call in calls if call.startswith(f"{command} ")]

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
        self.assertEqual(len(self.gh_calls("run list")), 1)
        self.assertIn("--branch main", self.gh_calls("run list")[0])

    def test_judges_by_the_completed_run_before_one_in_progress(self):
        repo = self.make_repo("project", with_workflows=True)
        self.set_runs(
            run("CI", "in_progress", "", 40),
            run("CI", "completed", "timed_out", 30),
        )
        self.assertEqual(self.scan(), [[str(repo), "workflow-failed", "30 timed_out CI"]])

    def test_reports_the_first_line_of_a_run_list_failure_as_unknown(self):
        repo = self.make_repo("project", with_workflows=True)
        self.env["FAKE_GH_RUN_ERROR"] = "HTTP 403: Resource not accessible"
        self.assertEqual(
            self.scan(), [[str(repo), "workflow-unknown", "HTTP 403: Resource not accessible"]]
        )

    def test_skips_the_run_list_for_a_repository_without_workflows(self):
        repo = self.make_repo("project", with_workflows=False)
        self.assertEqual(self.scan(), [[str(repo), "clean"]])
        self.assertEqual(self.gh_calls("run list"), [])

    def test_reports_who_spoke_last_in_each_open_issue(self):
        repo = self.make_repo("project", with_workflows=False)
        self.set_open(
            issues=[
                issue(4, "reporter", title="Unanswered"),
                issue(3, "reporter", "They replied", last_comment_by="reporter", participants=2),
                issue(2, "reporter", "I replied", last_comment_by=ME, participants=2),
                issue(1, ME, "Only me", last_comment_by=ME),
            ]
        )
        self.assertEqual(
            self.scan(),
            [
                [
                    str(repo),
                    "issue-open",
                    "#4 author=reporter last=reporter participants=1 Unanswered",
                ],
                [
                    str(repo),
                    "issue-open",
                    "#3 author=reporter last=reporter participants=2 They replied",
                ],
                [str(repo), "issue-open", "#2 author=reporter last=me participants=2 I replied"],
                [str(repo), "issue-open", "#1 author=me last=me participants=1 Only me"],
            ],
        )

    def test_reports_who_spoke_last_in_each_open_pull_request(self):
        repo = self.make_repo("project", with_workflows=False)
        self.set_open(
            pull_requests=[
                pull_request(5, "dependabot"),
                pull_request(4, "contributor", draft=True),
                pull_request(3, "contributor", spoken=comment(ME), participants=2),
                pull_request(2, "contributor", spoken=review(ME), participants=2),
                pull_request(1, ME, spoken=review("reviewer"), participants=2),
            ]
        )
        self.assertEqual(
            self.scan(),
            [
                [str(repo), "pr-open", "#5 author=dependabot last=dependabot participants=1 Title"],
                [
                    str(repo),
                    "pr-open",
                    "#4 author=contributor last=contributor participants=1 [draft] Title",
                ],
                [str(repo), "pr-open", "#3 author=contributor last=me participants=2 Title"],
                [str(repo), "pr-open", "#2 author=contributor last=me participants=2 Title"],
                [str(repo), "pr-open", "#1 author=me last=reviewer participants=2 Title"],
            ],
        )

    def test_counts_a_commit_newer_than_the_last_comment_as_speaking(self):
        repo = self.make_repo("project", with_workflows=False)
        self.set_open(
            pull_requests=[
                pull_request(
                    2,
                    "contributor",
                    spoken=comment(ME),
                    committed_at=AFTER_SPOKEN,
                    committer="helper",
                    participants=3,
                ),
                # GitHub cannot match every commit to an account, so the author of the pull
                # request stands in for the committer.
                pull_request(
                    1,
                    "contributor",
                    spoken=comment(ME),
                    committed_at=AFTER_SPOKEN,
                    participants=2,
                ),
            ]
        )
        self.assertEqual(
            self.scan(),
            [
                [str(repo), "pr-open", "#2 author=contributor last=helper participants=3 Title"],
                [
                    str(repo),
                    "pr-open",
                    "#1 author=contributor last=contributor participants=2 Title",
                ],
            ],
        )

    def test_reports_the_total_when_not_all_are_listed(self):
        repo = self.make_repo("project", with_workflows=False)
        self.set_open(
            issues=[issue(9, "reporter")],
            issue_total=51,
            pull_requests=[pull_request(8, "contributor")],
            pull_request_total=52,
        )
        self.assertEqual(
            self.scan(),
            [
                [str(repo), "issue-open", "#9 author=reporter last=reporter participants=1 Title"],
                [str(repo), "issue-open", "only the latest 1 of 51 are listed"],
                [
                    str(repo),
                    "pr-open",
                    "#8 author=contributor last=contributor participants=1 Title",
                ],
                [str(repo), "pr-open", "only the latest 1 of 52 are listed"],
            ],
        )

    def test_keeps_a_title_with_control_characters_in_one_field(self):
        repo = self.make_repo("project", with_workflows=False)
        self.set_open(issues=[issue(1, "reporter", title="a\tb\nc")])
        self.assertEqual(
            self.scan(),
            [[str(repo), "issue-open", "#1 author=reporter last=reporter participants=1 a b c"]],
        )

    def test_names_a_deleted_account_ghost(self):
        repo = self.make_repo("project", with_workflows=False)
        abandoned = issue(1, "reporter")
        abandoned["author"] = None
        self.set_open(issues=[abandoned])
        self.assertEqual(
            self.scan(),
            [[str(repo), "issue-open", "#1 author=ghost last=ghost participants=1 Title"]],
        )

    def test_reports_the_first_line_of_a_query_failure_as_unknown(self):
        repo = self.make_repo("project", with_workflows=False)
        self.env["FAKE_GH_API_ERROR"] = "gh: Resource not accessible"
        self.assertEqual(
            self.scan(), [[str(repo), "github-unknown", "gh: Resource not accessible"]]
        )


if __name__ == "__main__":
    unittest.main()
