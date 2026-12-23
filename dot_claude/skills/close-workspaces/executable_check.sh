#!/bin/bash
set -Eeu -o pipefail
# Without this, a git or herdr failure inside $(...) would go unnoticed and the workspace
# would be reported as clear.
shopt -s inherit_errexit

# Check whether herdr workspaces hold unfinished work, without changing anything.
# Usage: check.sh [workspace_id]...  (default: every workspace but the caller's own)
# Prints lines grouped by workspace: <workspace>\t<kind>\t<details>
# Notes:
#   agent             <pane> <status>  (an idle or done agent, whose conversation is still to be read)
#   no-agent          no details; no pane other than the caller's has an agent
#   not-a-repository  <directory>
# Reasons to keep the workspace:
#   agent-not-ready   <pane> <status>
#   command-running   <pane> <command line>  (anything in the foreground but a shell prompt, claude or hunk)
#   uncommitted       <repository> <n>  (changed and untracked files)
#   stash             <repository> <n>
#   unpushed          <repository> <n>  (commits on HEAD or any branch that no remote-tracking branch has)
#   check-failed      <directory>: first line of the git error
# Verdict:
#   clear             no details; printed when there is no reason to keep the workspace

die() {
  echo "check.sh: $*" >&2
  exit 1
}

# Prints a command-running line if the pane's foreground is something a close would cut off.
check_foreground() {
  local workspace=$1 pane=$2 info command
  info=$(herdr pane process-info --pane "$pane")
  # Only the leader of the foreground process group counts, because the others are its
  # children. A shell is at its prompt only if it is the pane's own shell; a running script
  # also appears under the name of a shell.
  command=$(jq -r '.result.process_info
    | .shell_pid as $shell
    | .foreground_process_group_id as $leader
    | (.foreground_processes | map(select(.pid == $leader)) | first) as $process
    | if $process == null then "(unknown)"
      elif ($process.name | IN("claude", "hunk")) then empty
      elif $leader == $shell and ($process.name | IN("bash", "fish", "sh", "zsh")) then empty
      else $process.cmdline | gsub("[\\t\\n]"; " ")
      end' <<<"$info")
  if [[ -n "$command" ]]; then
    printf '%s\tcommand-running\t%s %s\n' "$workspace" "$pane" "$command"
  fi
}

check_repository() {
  local workspace=$1 repo=$2 status stashes refs unpushed
  status=$(git -C "$repo" status --porcelain)
  if [[ -n "$status" ]]; then
    printf '%s\tuncommitted\t%s %d\n' "$workspace" "$repo" "$(wc -l <<<"$status")"
  fi

  stashes=$(git -C "$repo" stash list | wc -l)
  if [[ "$stashes" -ne 0 ]]; then
    printf '%s\tstash\t%s %d\n' "$workspace" "$repo" "$stashes"
  fi

  refs=(--branches)
  # HEAD does not resolve before the first commit
  if git -C "$repo" rev-parse --verify --quiet HEAD >/dev/null; then
    refs+=(HEAD)
  fi
  unpushed=$(git -C "$repo" rev-list --count "${refs[@]}" --not --remotes)
  if [[ "$unpushed" -ne 0 ]]; then
    printf '%s\tunpushed\t%s %d\n' "$workspace" "$repo" "$unpushed"
  fi
}

check_workspace() {
  local workspace=$1 panes notes='' reasons='' pane agent status dir output directories
  local -A repositories=()
  panes=$(jq -c --arg workspace "$workspace" \
    '.result.panes[] | select(.workspace_id == $workspace)' <<<"$PANES")

  local has_agent=false
  while IFS=$'\t' read -r pane agent status; do
    # The caller itself is always working while it runs this script
    if [[ "$agent" == true && "$pane" != "${HERDR_PANE_ID:-}" ]]; then
      has_agent=true
      if [[ "$status" == "idle" || "$status" == "done" ]]; then
        notes+=$(printf '%s\tagent\t%s %s' "$workspace" "$pane" "$status")$'\n'
      else
        reasons+=$(printf '%s\tagent-not-ready\t%s %s' "$workspace" "$pane" "$status")$'\n'
      fi
    fi
    output=$(check_foreground "$workspace" "$pane")
    reasons+=${output:+$output$'\n'}
  done < <(jq -r '[.pane_id, has("agent"), .agent_status] | @tsv' <<<"$panes")
  if [[ "$has_agent" == false && "$workspace" != "${HERDR_WORKSPACE_ID:-}" ]]; then
    notes+="$workspace"$'\tno-agent\n'
  fi

  directories=$(jq -r '.cwd, .foreground_cwd | values' <<<"$panes" | sort -u)
  while IFS= read -r dir; do
    # The message tells a directory outside any repository from one git cannot check
    if output=$(LC_ALL=C git -C "$dir" rev-parse --show-toplevel 2>&1); then
      repositories[$output]=1
    elif [[ "$output" == *'not a git repository'* ]]; then
      notes+=$(printf '%s\tnot-a-repository\t%s' "$workspace" "$dir")$'\n'
    else
      reasons+=$(printf '%s\tcheck-failed\t%s: %s' "$workspace" "$dir" "${output%%$'\n'*}")$'\n'
    fi
  done <<<"$directories"
  while IFS= read -r dir; do
    if [[ -n "$dir" ]]; then
      output=$(check_repository "$workspace" "$dir")
      reasons+=${output:+$output$'\n'}
    fi
  done < <(printf '%s\n' "${!repositories[@]}" | sort)

  printf '%s%s' "$notes" "$reasons"
  if [[ -z "$reasons" ]]; then
    printf '%s\tclear\n' "$workspace"
  fi
}

[[ "${HERDR_ENV:-}" == 1 ]] || die 'not inside herdr'

PANES=$(herdr pane list)
readonly PANES
ALL_WORKSPACES=$(jq -r '[.result.panes[].workspace_id] | unique[]' <<<"$PANES")
readonly ALL_WORKSPACES

WORKSPACES=("$@")
if [[ $# -eq 0 ]]; then
  while IFS= read -r workspace; do
    if [[ -n "$workspace" && "$workspace" != "${HERDR_WORKSPACE_ID:-}" ]]; then
      WORKSPACES+=("$workspace")
    fi
  done <<<"$ALL_WORKSPACES"
fi
readonly WORKSPACES

for workspace in "${WORKSPACES[@]}"; do
  grep -qxF -- "$workspace" <<<"$ALL_WORKSPACES" || die "$workspace: no such workspace"
done
for workspace in "${WORKSPACES[@]}"; do
  check_workspace "$workspace"
done
