#!/bin/bash
set -Eeu -o pipefail

# List what needs attention on this machine, without changing anything or using sudo.
# Prints one line per finding: <kind>\t<details>
#   reboot-required      no details
#   packages-upgradable  <n> <package>...
#   package-lists-stale  last success <date>  (the package lists were last fetched 3 or more days ago,
#                        so a missing packages-upgradable line proves nothing)
#   unit-failed          system|user <unit>  (one line per systemd unit)
#   mise-problem         first line of the problem or warning  (one line per item mise doctor lists,
#                        except a PATH warning about only Claude Code's rm guards)
#   disk-low             <mount point> space=<n>%|inodes=<n>%  (one line per file system on a disk
#                        with 80% or more in use)
#   check-skipped        <kind>: <reason>  (the check could not be made)
#   clean                no details; printed when none of the above apply

# Tests point these at temporary files.
readonly REBOOT_REQUIRED_FILE=${REBOOT_REQUIRED_FILE:-/var/run/reboot-required}
readonly APT_SUCCESS_STAMP=${APT_SUCCESS_STAMP:-/var/lib/apt/periodic/update-success-stamp}

readonly STALE_SECONDS=$((3 * 24 * 60 * 60))
readonly DISK_LIMIT=80

# The checks parse command output, which is translated in other locales.
export LC_ALL=C

FOUND=false

report() {
  local IFS=$'\t'
  printf '%s\n' "$*"
  FOUND=true
}

# Prints the first line of the last command's standard error that says something, or its
# exit status. apt's warning about its interface is printed on every call.
error_reason() {
  local status=$1 line
  while IFS= read -r line; do
    if [[ -n "$line" && "$line" != 'WARNING: apt does not have a stable CLI interface.'* ]]; then
      printf '%s\n' "$line"
      return
    fi
  done <"$ERROR"
  printf 'exit status %d\n' "$status"
}

# Reports the check as skipped and fails if the command is missing.
require() {
  local command=$1 check=$2
  if ! command -v "$command" >/dev/null; then
    report check-skipped "$check: $command not found"
    return 1
  fi
}

check_reboot() {
  if [[ -e "$REBOOT_REQUIRED_FILE" ]]; then
    report reboot-required
    return
  fi
  # Only package installations on apt-based systems create the file, so its absence
  # means nothing elsewhere.
  require apt reboot-required || return 0
}

check_packages() {
  local output status reason line
  local -a packages=()
  require apt packages-upgradable || return 0
  if output=$(apt list --upgradable 2>"$ERROR"); then
    while IFS= read -r line; do
      if [[ "$line" == */* ]]; then
        packages+=("${line%%/*}")
      fi
    done <<<"$output"
    if [[ ${#packages[@]} -ne 0 ]]; then
      report packages-upgradable "${#packages[@]} ${packages[*]}"
    fi
  else
    status=$?
    reason=$(error_reason "$status")
    report check-skipped "packages-upgradable: $reason"
  fi
}

check_package_lists() {
  local updated now date
  require apt package-lists-stale || return 0
  if [[ ! -e "$APT_SUCCESS_STAMP" ]]; then
    report check-skipped "package-lists-stale: $APT_SUCCESS_STAMP not found"
    return
  fi
  updated=$(stat -c %Y "$APT_SUCCESS_STAMP")
  now=$(date +%s)
  if [[ $((now - updated)) -ge "$STALE_SECONDS" ]]; then
    date=$(date -d "@$updated" +%F)
    report package-lists-stale "last success $date"
  fi
}

check_units() {
  local scope=$1 output status reason unit
  require systemctl "unit-failed ($scope)" || return 0
  if output=$(systemctl "--$scope" --failed --plain --no-legend --no-pager 2>"$ERROR"); then
    while read -r unit _; do
      if [[ -n "$unit" ]]; then
        report unit-failed "$scope $unit"
      fi
    done <<<"$output"
  else
    status=$?
    reason=$(error_reason "$status")
    report check-skipped "unit-failed ($scope): $reason"
  fi
}

check_mise() {
  local output status=0 items reason line
  require mise mise-problem || return 0
  # From the home directory, so that the configuration of the project the caller happens
  # to be in is not checked.
  output=$(cd "$HOME" && mise doctor 2>"$ERROR") || status=$?
  # A failed background update is only a warning, which leaves the exit status at 0, and
  # --json omits some of the problems, so the lists in the text output are what counts.
  # Claude Code puts a directory under ~/.claude/rm-guard/ holding only rm at the front of
  # PATH in its sessions, so a warning that only those directories precede the mise tool
  # paths is about the caller's session, not the user's shell.
  items=$(awk -v guard="$HOME/.claude/rm-guard/" '
    function flush() {
      if (item != "" && !(path_item && paths > 0 && guards_only)) print item
      item = ""; path_item = 0; paths = 0; guards_only = 1
    }
    /^[0-9]+ (warning|problem)s? found:$/ { flush(); listed = 1; next }
    !listed { next }
    /^[0-9]+\. / {
      flush()
      item = $0
      sub(/^[0-9]+\. /, "", item)
      path_item = item ~ /^mise tool paths are not first in PATH/
      next
    }
    path_item && /^ +[~\/]/ {
      path = $0
      sub(/^ +/, "", path)
      paths++
      if (index(path, "~/.claude/rm-guard/") != 1 && index(path, guard) != 1) guards_only = 0
      next
    }
    /^$/ { flush() }
    END { flush() }' <<<"$output")
  if [[ -n "$items" ]]; then
    while IFS= read -r line; do
      report mise-problem "$line"
    done <<<"$items"
  elif [[ "$status" -ne 0 ]]; then
    reason=$(error_reason "$status")
    report mise-problem "mise doctor failed: $reason"
  fi
}

check_disks() {
  local resource=$1 options=$2 output status=0 reason low line
  require df "disk-low ($resource)" || return 0
  # df prints the file systems it can read even when it fails on another one.
  output=$(df "$options" 2>"$ERROR") || status=$?
  # squashfs and iso9660 images are read-only and always full.
  low=$(awk -v limit="$DISK_LIMIT" -v resource="$resource" '
    $1 ~ /^\/dev\// && $2 != "squashfs" && $2 != "iso9660" && $6 + 0 >= limit {
      used = $6
      # The mount point is the rest of the line because it may contain spaces.
      sub(/^([^ ]+ +){6}/, "")
      print $0 " " resource "=" used
    }' <<<"$output")
  if [[ -n "$low" ]]; then
    while IFS= read -r line; do
      report disk-low "$line"
    done <<<"$low"
  fi
  if [[ "$status" -ne 0 ]]; then
    reason=$(error_reason "$status")
    report check-skipped "disk-low ($resource): $reason"
  fi
}

ERROR=$(mktemp)
readonly ERROR
trap 'rm -f "$ERROR"' EXIT

check_reboot
check_packages
check_package_lists
check_units system
check_units user
check_mise
check_disks space -PT
check_disks inodes -PiT

if [[ "$FOUND" == false ]]; then
  echo clean
fi
