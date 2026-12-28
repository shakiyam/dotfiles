#!/bin/bash
set -Eeu -o pipefail
# Without this, a git or herdr failure inside $(...) would go unnoticed
shopt -s inherit_errexit

# Wait until the work handed to a repository workspace is pushed and the workspace can be
# closed, without changing anything.
# Usage: wait-pushed.sh <workspace_id> <repository> <base_commit>
# base_commit is HEAD from before the work started. Before the first commit nothing is
# unpushed either, so only a HEAD that differs from it, with no unpushed commits, counts as pushed.
# Prints one result and exits 0:
#   ready\t<workspace>\t<HEAD>   pushed, and check.sh of close-workspaces reports clear
#   kept\t<workspace>\t<HEAD>    pushed, but not clear within the grace period; the output of
#                                check.sh follows
#   gone\t<workspace>            the workspace no longer exists
# To wait for the next push, start again with the printed HEAD as base_commit.
# Exits 1 when a command fails, or when the Claude Code process that started the wait, found
# among the ancestors, is gone; without such an ancestor the wait does not end this way.
# WAIT_PUSHED_INTERVAL sets the polling interval in seconds (default 15), and
# WAIT_PUSHED_GRACE the grace period in whole seconds (default 300).

die() {
  echo "wait-pushed.sh: $*" >&2
  exit 1
}

find_owner() {
  local pid=$PPID comm
  while [[ $pid -gt 1 ]]; do
    comm=$(ps -o comm= -p "$pid") || return 0
    if [[ $comm == claude ]]; then
      echo "$pid"
      return 0
    fi
    pid=$(ps -o ppid= -p "$pid" | tr -d ' ')
  done
}

workspace_exists() {
  local panes exists
  panes=$(herdr pane list) || die 'herdr pane list failed'
  # Compared as text so that unreadable output is not taken for a missing workspace
  exists=$(jq --arg workspace "$WORKSPACE" 'any(.result.panes[]; .workspace_id == $workspace)' <<<"$panes") \
    || die 'cannot read the output of herdr pane list'
  [[ $exists == true ]]
}

[[ $# -eq 3 ]] || die 'usage: wait-pushed.sh <workspace_id> <repository> <base_commit>'
readonly WORKSPACE=$1 REPOSITORY=$2 BASE=$3
readonly INTERVAL=${WAIT_PUSHED_INTERVAL:-15}
readonly GRACE=${WAIT_PUSHED_GRACE:-300}
SKILL_DIR=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
readonly CHECK="$SKILL_DIR/../close-workspaces/check.sh"
OWNER=$(find_owner)
readonly OWNER

PUSHED_HEAD=''
while true; do
  if [[ -n $OWNER ]] && ! kill -0 "$OWNER" 2>/dev/null; then
    die "Claude Code process $OWNER that started the wait has ended"
  fi
  if ! workspace_exists; then
    printf 'gone\t%s\n' "$WORKSPACE"
    exit 0
  fi

  HEAD=$(git -C "$REPOSITORY" rev-parse HEAD)
  UNPUSHED=$(git -C "$REPOSITORY" rev-list --count --branches HEAD --not --remotes)
  if [[ $HEAD != "$BASE" && $UNPUSHED -eq 0 ]]; then
    # Another push starts the grace period again
    if [[ $HEAD != "$PUSHED_HEAD" ]]; then
      PUSHED_HEAD=$HEAD
      PUSHED_AT=$SECONDS
    fi
    if REPORT=$("$CHECK" "$WORKSPACE"); then
      if grep -qxF "$WORKSPACE"$'\tclear' <<<"$REPORT"; then
        printf 'ready\t%s\t%s\n' "$WORKSPACE" "$HEAD"
        exit 0
      elif [[ $((SECONDS - PUSHED_AT)) -ge $GRACE ]]; then
        printf 'kept\t%s\t%s\n%s\n' "$WORKSPACE" "$HEAD" "$REPORT"
        exit 0
      fi
    elif workspace_exists; then
      # check.sh also fails when the workspace is closed meanwhile, which the next round reports
      die "check.sh failed for $WORKSPACE"
    fi
  fi
  sleep "$INTERVAL"
done
