# TODO

- TODO#2 When starting to use git worktrees, add a worktree workflow to `dot_claude/CLAUDE.md`: a short-lived branch merged with `git merge --ff-only` for medium tasks, `git merge --no-ff` with the decision record in the merge commit for large tasks, and design memos at `docs/design/TODO<n>.md` that are deleted on completion.
- TODO#3 Block denied commands in a `case` branch inside `$(...)` in `dot_claude/hooks/executable_bash-guard.py`: `find_closing_parenthesis` takes the `)` of a pattern without an opening parenthesis for the end of the substitution, so the commands of the branch are read as arguments outside it. Recognize `case ... esac` there, and add tests to `tests/test_bash_guard.py` for a denied command in a branch, both with and without double quotes around the substitution, while the existing harmless `case` test keeps passing.

Next ID: TODO#4
