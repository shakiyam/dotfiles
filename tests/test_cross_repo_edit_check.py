import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HOOK = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "hooks"
    / "executable_cross-repo-edit-check.py"
)


# A stand-in for `chezmoi source-path` that knows one deployed file, so the tests
# do not depend on what the host's chezmoi manages.
FAKE_CHEZMOI = """#!/bin/sh
if [ "$1" = source-path ] && [ "$2" = "{deployed}" ]; then
  echo "{source}"
  exit 0
fi
echo "chezmoi: $2: not managed" >&2
exit 1
"""


class CrossRepoEditCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(os.path.realpath(temporary.name))
        # The session's own repository, a sibling repository, a repository whose .git is
        # a file as in a worktree or submodule, and a directory outside any repository.
        self.session_repo = root / "session-repo"
        self.sibling_repo = root / "sibling-repo"
        self.worktree_repo = root / "worktree-repo"
        self.outside = root / "outside"
        (self.session_repo / ".git").mkdir(parents=True)
        (self.session_repo / "src").mkdir()
        (self.session_repo / "docs").mkdir()
        (self.sibling_repo / ".git").mkdir(parents=True)
        self.worktree_repo.mkdir()
        (self.worktree_repo / ".git").write_text("gitdir: /elsewhere\n")
        self.outside.mkdir()
        self.nested_repo = self.session_repo / "vendor" / "nested"
        (self.nested_repo / ".git").mkdir(parents=True)
        # A dotfile deployed outside any repository from a source in the sibling
        # repository, and directories that hold a fake chezmoi or no chezmoi at all.
        self.deployed = root / "home" / ".claude" / "hooks" / "guard.py"
        self.deployed.parent.mkdir(parents=True)
        self.deployed.write_text("")
        self.deployed_source = self.sibling_repo / "dot_claude" / "hooks" / "executable_guard.py"
        self.fake_bin = root / "fake-bin"
        self.fake_bin.mkdir()
        fake_chezmoi = self.fake_bin / "chezmoi"
        fake_chezmoi.write_text(
            FAKE_CHEZMOI.format(deployed=self.deployed, source=self.deployed_source)
        )
        fake_chezmoi.chmod(0o755)
        self.empty_bin = root / "empty-bin"
        self.empty_bin.mkdir()

    def run_hook(
        self, tool_input, project_dir=None, cwd="/", tool_name="Edit", raw_input=None, bin_dir=None
    ):
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": str(cwd),
        }
        env = {key: value for key, value in os.environ.items() if key != "CLAUDE_PROJECT_DIR"}
        env["PATH"] = str(bin_dir or self.fake_bin)
        if project_dir is not None:
            env["CLAUDE_PROJECT_DIR"] = str(project_dir)
        return subprocess.run(
            [sys.executable, "-I", str(HOOK)],
            input=json.dumps(event) if raw_input is None else raw_input,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def assert_denies(self, result, path, repo):
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        # Claude Code shows a deny reason to Claude, so the reason must name the file,
        # its repository, and the workflow to switch to.
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(str(path), output["permissionDecisionReason"])
        self.assertIn(str(repo), output["permissionDecisionReason"])
        self.assertIn("orchestrate-repos", output["permissionDecisionReason"])

    def assert_allows(self, result):
        # An empty stdout with exit 0 leaves the decision to the usual permission flow.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_denies_when_a_session_outside_any_repository_edits_a_repository(self):
        target = self.sibling_repo / "Makefile"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.outside)
        self.assert_denies(result, target, self.sibling_repo)

    def test_denies_when_a_repository_session_edits_a_sibling_repository(self):
        target = self.sibling_repo / "AGENTS.md"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo)
        self.assert_denies(result, target, self.sibling_repo)

    def test_denies_when_writing_a_new_deep_path_in_another_repository(self):
        target = self.sibling_repo / "new" / "dir" / "file.txt"
        result = self.run_hook(
            {"file_path": str(target), "content": ""},
            project_dir=self.session_repo,
            tool_name="Write",
        )
        self.assert_denies(result, target, self.sibling_repo)

    def test_denies_for_a_notebook_in_another_repository(self):
        target = self.sibling_repo / "analysis.ipynb"
        result = self.run_hook(
            {"notebook_path": str(target), "new_source": ""},
            project_dir=self.session_repo,
            tool_name="NotebookEdit",
        )
        self.assert_denies(result, target, self.sibling_repo)

    def test_denies_for_a_repository_whose_git_entry_is_a_file(self):
        target = self.worktree_repo / "README.md"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo)
        self.assert_denies(result, target, self.worktree_repo)

    def test_denies_for_a_repository_nested_in_the_session_repository(self):
        target = self.nested_repo / "lib.py"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo)
        self.assert_denies(result, target, self.nested_repo)

    def test_allows_a_file_in_the_session_repository(self):
        target = self.session_repo / "src" / "main.py"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo)
        self.assert_allows(result)

    def test_allows_another_part_of_the_repository_when_started_in_a_subdirectory(self):
        target = self.session_repo / "docs" / "guide.md"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo / "src")
        self.assert_allows(result)

    def test_allows_a_file_outside_any_repository(self):
        target = self.outside / "notes.md"
        result = self.run_hook({"file_path": str(target)}, project_dir=self.session_repo)
        self.assert_allows(result)

    def test_denies_a_deployed_dotfile_whose_source_is_in_another_repository(self):
        result = self.run_hook({"file_path": str(self.deployed)}, project_dir=self.outside)
        self.assert_denies(result, self.deployed, self.sibling_repo)
        # The deployed path alone does not explain the denial, so the reason must also
        # point at the source file.
        reason = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(str(self.deployed_source), reason)

    def test_allows_a_deployed_dotfile_from_the_session_of_its_source_repository(self):
        result = self.run_hook({"file_path": str(self.deployed)}, project_dir=self.sibling_repo)
        self.assert_allows(result)

    def test_allows_a_file_outside_any_repository_when_chezmoi_is_missing(self):
        target = self.outside / "notes.md"
        result = self.run_hook(
            {"file_path": str(target)}, project_dir=self.session_repo, bin_dir=self.empty_bin
        )
        self.assert_allows(result)

    def test_uses_the_event_cwd_when_the_project_dir_is_not_set(self):
        sibling_target = self.sibling_repo / "Makefile"
        own_target = self.session_repo / "src" / "main.py"
        # The same cwd must flag the sibling and pass its own repository, which shows
        # that the cwd, not some other default, became the session's repository.
        self.assert_denies(
            self.run_hook({"file_path": str(sibling_target)}, cwd=self.session_repo),
            sibling_target,
            self.sibling_repo,
        )
        self.assert_allows(self.run_hook({"file_path": str(own_target)}, cwd=self.session_repo))

    def test_lets_the_edit_through_when_the_input_cannot_be_read(self):
        result = self.run_hook({}, raw_input="not json", project_dir=self.session_repo)
        # Exit 1 is a non-blocking hook error, so the edit proceeds: the check is a
        # reminder of the workflow, not a security boundary.
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("cross-repo-edit-check: "), result.stderr)


if __name__ == "__main__":
    unittest.main()
