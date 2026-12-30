#!/bin/bash
set -Eeu -o pipefail

# List unfinished work in the repositories directly under a root directory
# (default: $HOME) and in the chezmoi source directory, after fetching all remotes.
# Prints lines sorted by repository: <repository>\t<kind>\t<details>
#   fetch-failed      first line of the git error
#   uncommitted       staged=<n> unstaged=<n> untracked=<n>
#   ahead             <branch> <n>  (one line per branch)
#   behind            <branch> <n>  (one line per branch)
#   no-upstream       <branch>      (one line per branch; "(gone)" if the upstream was deleted)
#   stash             <n>
#   todo-file         <path> items=<n>  (tracked TODO.md; items are "- TODO#<n>" lines)
#   todo-comment      <path>:<line>:<text>  (one line per line containing TODO, FIXME, XXX or HACK, excluding mentions of TODO.md and TODO#<n> IDs)
#   workflow-failed   <run-id> <conclusion> <workflow>  (one line per GitHub Actions workflow whose latest
#                     completed run on the default branch, among the latest 50 runs, failed, timed out or
#                     failed to start; only for repositories with .github/workflows)
#   workflow-unknown  first line of the gh error, or why the default branch is unknown
#   issue-open        #<n> author=<login> last=<login> participants=<n> <title>  (one line per open issue)
#   pr-open           #<n> author=<login> last=<login> participants=<n> [draft] <title>  (one line per open
#                     pull request; "[draft] " only for drafts)
#                     For both kinds, last is who spoke last: the author if nobody replied, and for a pull
#                     request also whoever committed after the last comment or review. The user is "me".
#                     An extra "only the latest <n> of <n> are listed" line follows if there are too many.
#   github-unknown    first line of the gh error from listing issues and pull requests
#   clean             no details; printed when none of the above apply

die() {
  echo "$*" >&2
  exit 1
}

if [[ $# -gt 1 ]]; then
  die "Usage: scan.sh [root_directory]"
fi

if ! ROOT=$(cd "${1:-$HOME}" && pwd -P); then
  die "Directory not found: ${1:-$HOME}"
fi
readonly ROOT

list_repositories() {
  local dir source
  for dir in "$ROOT"/*/; do
    if [[ -e "$dir.git" ]]; then
      (cd "$dir" && pwd -P)
    fi
  done
  if source=$(chezmoi source-path 2>/dev/null) && [[ -e "$source/.git" ]]; then
    (cd "$source" && pwd -P)
  fi
}

# Prints workflow-failed or workflow-unknown lines for the repository, or nothing if
# every workflow's latest completed run succeeded.
scan_workflows() {
  local repo=$1 remote_head branch runs
  if ! remote_head=$(git -C "$repo" symbolic-ref --quiet --short refs/remotes/origin/HEAD); then
    printf '%s\tworkflow-unknown\t%s\n' "$repo" "origin/HEAD is not set"
    return
  fi
  branch=${remote_head#origin/}
  # gh lists the newest run first, so the first completed run of each workflow is its
  # latest result. cancelled is left out because concurrency settings cancel superseded
  # runs routinely.
  # shellcheck disable=SC2016 # $run in the filter is a jq variable, not a shell one
  if ! runs=$(cd "$repo" && gh run list --branch "$branch" --limit 50 \
    --json workflowName,status,conclusion,databaseId \
    --jq 'reduce (.[] | select(.status == "completed")) as $run ({};
            if has($run.workflowName) then . else .[$run.workflowName] = $run end)
          | .[]
          | select(.conclusion == "failure" or .conclusion == "timed_out" or .conclusion == "startup_failure")
          | "\(.databaseId) \(.conclusion) \(.workflowName)"' 2>"$GH_ERROR"); then
    printf '%s\tworkflow-unknown\t%s\n' "$repo" "$(head -n 1 "$GH_ERROR")"
    return
  fi
  local line
  while IFS= read -r line; do
    printf '%s\tworkflow-failed\t%s\n' "$repo" "$line"
  done < <(printf '%s' "$runs" | grep -v '^$' || true)
}

# Prints issue-open, pr-open or github-unknown lines for the repository, or nothing if
# no issue or pull request is open.
scan_github() {
  local repo=$1 query filter lines line
  # One query for everything, because each call takes a noticeable part of a second.
  # shellcheck disable=SC2016 # $owner and $name are GraphQL variables, not shell ones
  query='query($owner: String!, $name: String!) {
    viewer { login }
    repository(owner: $owner, name: $name) {
      issues(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
        totalCount
        nodes {
          number title author { login } participants { totalCount }
          comments(last: 1) { nodes { author { login } } }
        }
      }
      pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
        totalCount
        nodes {
          number title isDraft createdAt author { login } participants { totalCount }
          timelineItems(last: 1, itemTypes: [ISSUE_COMMENT, PULL_REQUEST_REVIEW]) {
            nodes {
              ... on IssueComment { author { login } createdAt }
              ... on PullRequestReview { author { login } submittedAt }
            }
          }
          commits(last: 1) { nodes { commit { committedDate author { user { login } } } } }
        }
      }
    }
  }'
  # The author of a deleted account is null, and GitHub shows it as ghost. Titles are
  # written by others, so control characters must not break the line format.
  # shellcheck disable=SC2016 # $me and the like are jq variables, not shell ones
  filter='.data
    | .viewer.login as $me
    | def name: (.login // "ghost") | if . == $me then "me" else . end;
      def describe($last): "#\(.number) author=\(.author | name) last=\($last | name) participants=\(.participants.totalCount) \(if .isDraft then "[draft] " else "" end)\(.title | gsub("[[:cntrl:]]"; " "))";
      def rest($kind): (.nodes | length) as $listed
        | select(.totalCount > $listed)
        | "\($kind)\tonly the latest \($listed) of \(.totalCount) are listed";
      .repository
    | (.issues
        | (.nodes[] | (.comments.nodes[0] // .) as $spoken | "issue-open\t\(describe($spoken.author))"),
          rest("issue-open")),
      (.pullRequests
        | (.nodes[]
            | (.timelineItems.nodes[0] // .) as $spoken
            | .commits.nodes[0].commit as $commit
            | (if $commit.committedDate > ($spoken.submittedAt // $spoken.createdAt)
                then $commit.author.user // .author
                else $spoken.author end) as $last
            | "pr-open\t\(describe($last))"),
          rest("pr-open"))'
  if ! lines=$(cd "$repo" && gh api graphql -F owner='{owner}' -F name='{repo}' \
    -f query="$query" --jq "$filter" 2>"$GH_ERROR"); then
    printf '%s\tgithub-unknown\t%s\n' "$repo" "$(head -n 1 "$GH_ERROR")"
    return
  fi
  while IFS= read -r line; do
    printf '%s\t%s\n' "$repo" "$line"
  done < <(printf '%s' "$lines" | grep -v '^$' || true)
}

scan() {
  local repo=$1 found=false line

  local error
  if ! error=$(GIT_TERMINAL_PROMPT=0 git -C "$repo" fetch --all --prune --quiet 2>&1); then
    printf '%s\tfetch-failed\t%s\n' "$repo" "${error%%$'\n'*}"
    found=true
  fi

  local staged=0 unstaged=0 untracked=0
  while IFS= read -r line; do
    if [[ "${line:0:2}" == '??' ]]; then
      untracked=$((untracked + 1))
      continue
    fi
    if [[ "${line:0:1}" != ' ' ]]; then
      staged=$((staged + 1))
    fi
    if [[ "${line:1:1}" != ' ' ]]; then
      unstaged=$((unstaged + 1))
    fi
  done < <(git -C "$repo" status --porcelain)
  if [[ $((staged + unstaged + untracked)) -ne 0 ]]; then
    printf '%s\tuncommitted\tstaged=%d unstaged=%d untracked=%d\n' "$repo" "$staged" "$unstaged" "$untracked"
    found=true
  fi

  local branch upstream ahead behind
  while IFS=$'\t' read -r branch upstream; do
    if [[ -z "$upstream" ]]; then
      printf '%s\tno-upstream\t%s\n' "$repo" "$branch"
      found=true
      continue
    fi
    if ! git -C "$repo" rev-parse --verify --quiet "$upstream" >/dev/null; then
      printf '%s\tno-upstream\t%s (gone)\n' "$repo" "$branch"
      found=true
      continue
    fi
    read -r ahead behind < <(git -C "$repo" rev-list --left-right --count "refs/heads/$branch...$upstream")
    if [[ "$ahead" -ne 0 ]]; then
      printf '%s\tahead\t%s %d\n' "$repo" "$branch" "$ahead"
      found=true
    fi
    if [[ "$behind" -ne 0 ]]; then
      printf '%s\tbehind\t%s %d\n' "$repo" "$branch" "$behind"
      found=true
    fi
  done < <(git -C "$repo" for-each-ref --format=$'%(refname:lstrip=2)\t%(upstream)' refs/heads)

  local stashes
  stashes=$(git -C "$repo" stash list | wc -l)
  if [[ "$stashes" -ne 0 ]]; then
    printf '%s\tstash\t%d\n' "$repo" "$stashes"
    found=true
  fi

  local path items
  while IFS= read -r path; do
    if [[ ! -f "$repo/$path" ]]; then
      continue
    fi
    items=$(grep -cE '^- TODO#[0-9]+ ' "$repo/$path" || true)
    printf '%s\ttodo-file\t%s items=%d\n' "$repo" "$path" "$items"
    found=true
  done < <(git -C "$repo" ls-files -- ':(glob)**/TODO.md')

  while IFS= read -r line; do
    printf '%s\ttodo-comment\t%s\n' "$repo" "$line"
    found=true
  done < <(git -C "$repo" grep -nIP '\b(TODO|FIXME|XXX|HACK)\b(?!\.md|#)' -- . ':(exclude,glob)**/TODO.md' || true)

  local workflows
  if [[ -d "$repo/.github/workflows" ]]; then
    workflows=$(scan_workflows "$repo")
    if [[ -n "$workflows" ]]; then
      printf '%s\n' "$workflows"
      found=true
    fi
  fi

  local github
  github=$(scan_github "$repo")
  if [[ -n "$github" ]]; then
    printf '%s\n' "$github"
    found=true
  fi

  if [[ "$found" == false ]]; then
    printf '%s\tclean\n' "$repo"
  fi
}

GH_ERROR=$(mktemp)
readonly GH_ERROR
trap 'rm -f "$GH_ERROR"' EXIT

mapfile -t REPOSITORIES < <(list_repositories | sort -u)
readonly REPOSITORIES
if [[ ${#REPOSITORIES[@]} -eq 0 ]]; then
  die "No repositories found under $ROOT"
fi

for repo in "${REPOSITORIES[@]}"; do
  scan "$repo"
done
