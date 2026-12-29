#!/usr/bin/env bash
#
# Delete old GitHub Actions artifacts from a list of repositories, or show
# how much storage they use.
# Requires the GitHub CLI (https://cli.github.com), logged in with `gh auth login`.

set -euo pipefail

default_file="repos.txt"

usage() {
  cat <<EOF
Usage: cleanup-artifacts.sh [options] [repo ...]

With no arguments, it reads $default_file from the current folder and asks
whether to test, delete or check usage, until you choose to exit.

Repos can be "owner/name", or just "name" for your own repositories.
If none are given, they are read from $default_file in the current folder.

Options:
  -f, --file FILE   Read repos from FILE instead, one per line ("-" for stdin).
                    Blank lines and # comments are ignored.
  -d, --days N      Only artifacts older than N days (default 7, 0 = all)
      --test        Only list what would be deleted (the default)
      --delete      Really delete. This cannot be undone.
      --usage       Show current storage and this month's usage
  -h, --help        Show this help
EOF
}

die() { echo "Error: $*" >&2; exit 2; }
mb() { awk -v b="$1" 'BEGIN { printf "%.1f MB", b / 1048576 }'; }

days=7
mode=test
interactive=false
repos=""
me=""

add_repos() { # reads repos from stdin, one per line
  local line
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    line="$(printf '%s' "$line" | tr -d '[:space:]')"
    if [[ -n "$line" ]]; then repos+="$line"$'\n'; fi
  done
}

if (($# == 0)); then
  # Only ask if someone is there to answer.
  [[ -t 0 ]] || { usage >&2; exit 2; }
  interactive=true
fi

while (($#)); do
  case "$1" in
    -f | --file)
      [[ $# -ge 2 ]] || die "$1 needs a file name"
      if [[ "$2" == "-" ]]; then
        add_repos
      else
        [[ -r "$2" ]] || die "cannot read $2"
        add_repos <"$2"
      fi
      [[ -n "$repos" ]] || die "no repos found in $2"
      shift 2
      ;;
    -d | --days)
      [[ $# -ge 2 ]] || die "$1 needs a number"
      days="$2"
      shift 2
      ;;
    --test) mode=test; shift ;;
    --delete) mode=delete; shift ;;
    --usage) mode=usage; shift ;;
    -h | --help) usage; exit 0 ;;
    -*) die "unknown option $1 (see --help)" ;;
    *) repos+="$1"$'\n'; shift ;;
  esac
done

[[ "$days" =~ ^(0|[1-9][0-9]*)$ ]] || die "--days must be a whole number, got '$days'"

if [[ -z "$repos" ]]; then
  [[ -f "$default_file" && -r "$default_file" ]] ||
    die "no $default_file in $PWD. Create it with one repo per line."
  add_repos <"$default_file"
  [[ -n "$repos" ]] || die "$default_file has no repos in it"
fi

command -v gh >/dev/null || die "the GitHub CLI (gh) is not installed"
gh auth status >/dev/null 2>&1 || die "gh is not logged in, run: gh auth login"

# Remove duplicates, and add the owner to bare names.
names="$(printf '%s' "$repos" | awk '!seen[$0]++')"
repos=""
problems=0
while IFS= read -r repo; do
  if [[ "$repo" != */* ]]; then
    [[ -n "$me" ]] || me="$(gh api user --jq .login </dev/null)"
    repo="$me/$repo"
  fi
  if [[ "$repo" =~ ^[A-Za-z0-9_-]+/[A-Za-z0-9._-]+$ ]]; then
    repos+="$repo"$'\n'
  else
    echo "$repo: not a valid repository name, skipped" >&2
    problems=$((problems + 1))
  fi
done <<<"$names"
[[ -n "$repos" ]] || die "no valid repos to check"

list_artifacts() { # list_artifacts REPO JQ_CONDITION: id, size, date, name
  gh api --paginate "repos/$1/actions/artifacts?per_page=100" --jq "
    .artifacts[] | select(.expired | not) | select($2)
    | [.id, .size_in_bytes, .created_at, .name] | @tsv" </dev/null
}

run_cleanup() {
  local verb="Would delete" repo list count bytes id size created name
  local total_count=0 total_bytes=0
  if [[ "$mode" == delete ]]; then verb="Deleted"; fi

  while IFS= read -r repo; do
    # Fetch the full list first, so deleting doesn't shift the pages.
    if ! list="$(list_artifacts "$repo" \
      "(.created_at | fromdateiso8601) < (now - $days * 86400)")"; then
      echo "$repo: could not list artifacts, skipped" >&2
      problems=$((problems + 1))
      continue
    fi

    count=0
    bytes=0
    while IFS=$'\t' read -r id size created name; do
      [[ -n "$id" ]] || continue
      if [[ "$mode" == delete ]] &&
        ! gh api --method DELETE "repos/$repo/actions/artifacts/$id" </dev/null >/dev/null; then
        echo "$repo: could not delete $name" >&2
        problems=$((problems + 1))
        continue
      fi
      echo "  $verb $name ($(mb "$size"), $created)"
      count=$((count + 1))
      bytes=$((bytes + size))
    done <<<"$list"

    echo "$repo: $verb $count artifacts, $(mb "$bytes")"
    total_count=$((total_count + count))
    total_bytes=$((total_bytes + bytes))
  done < <(printf '%s' "$repos")

  echo
  echo "Total: $verb $total_count artifacts, $(mb "$total_bytes")"
  if [[ "$mode" == test ]]; then echo "This was a test, nothing was deleted."; fi
}

show_month() { # show_month OWNER: storage billed to the account this month
  local owner="$1" type path scope year month report
  type="$(gh api "users/$owner" --jq .type </dev/null 2>/dev/null)" || type=""
  if [[ "$type" == Organization ]]; then
    path="organizations/$owner" scope="admin:org"
  else
    path="users/$owner" scope="user"
  fi
  year="$(date -u +%Y)"
  month="$(date -u +%m)"
  month="${month#0}"

  # Caches and custom images have their own allowances, so leave them out.
  if ! report="$(gh api "$path/settings/billing/usage?year=$year&month=$month" --jq '
      .usageItems[]
      | select((.unitType | ascii_downcase | gsub("[^a-z]"; "")) == "gigabytehours")
      | select(.product | ascii_downcase | . == "actions" or . == "packages")
      | select(.sku | ascii_downcase | test("cache|image") | not)
      | [(.product | ascii_downcase), .quantity] | @tsv' </dev/null 2>/dev/null)"; then
    echo "  $owner: could not read billing. You may need to allow it first:"
    echo "    gh auth refresh -h github.com -s $scope"
    return
  fi

  printf '%s\n' "$report" | awk -F'\t' -v owner="$owner" -v y="$year" -v m="$month" '
    { used[$1] += $2 }
    END {
      split("31 28 31 30 31 30 31 31 30 31 30 31", len, " ")
      if (y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)) len[2] = 29
      hours = len[m] * 24
      printf "  %s: %.3f GB (artifacts %.3f, packages %.3f)\n", owner,
        (used["actions"] + used["packages"]) / hours,
        used["actions"] / hours, used["packages"] / hours
    }'
}

run_usage() {
  local repo list count bytes total_count=0 total_bytes=0 owner

  echo "Artifacts stored right now:"
  while IFS= read -r repo; do
    if ! list="$(list_artifacts "$repo" true)"; then
      echo "  $repo: could not list artifacts, skipped" >&2
      problems=$((problems + 1))
      continue
    fi
    read -r count bytes < <(printf '%s' "$list" |
      awk -F'\t' '{ n++; b += $2 } END { printf "%d %.0f\n", n, b }')
    echo "  $repo: $count artifacts, $(mb "$bytes")"
    total_count=$((total_count + count))
    total_bytes=$((total_bytes + bytes))
  done < <(printf '%s' "$repos")
  echo "  Total: $total_count artifacts, $(mb "$total_bytes")"

  echo
  echo "Counted toward the storage limit this month (all repos in the account):"
  while IFS= read -r owner; do
    show_month "$owner"
  done < <(printf '%s' "$repos" | cut -d/ -f1 | sort -fu)
  echo
  echo "Included per month: Free 0.5 GB, Pro 1 GB, Team 2 GB."
  echo "The monthly figure does not go down when you delete artifacts."
}

run_mode() {
  if [[ "$mode" == usage ]]; then run_usage; else run_cleanup; fi
  if ((problems > 0)); then
    echo "$problems problem(s), see the messages above." >&2
  fi
}

if ! $interactive; then
  run_mode
  if ((problems > 0)); then exit 1; fi
  exit 0
fi

echo "Found $(printf '%s' "$repos" | wc -l | tr -d ' ') repos in $default_file."
while :; do
  echo
  echo "  1) Test: list artifacts older than $days days, delete nothing"
  echo "  2) Delete: permanently delete artifacts older than $days days"
  echo "  3) Check current usage"
  echo "  4) Exit"
  echo
  IFS= read -r -p "Choose [1-4]: " answer || { echo; exit 0; }
  case "$answer" in
    1) mode=test ;;
    2) mode=delete ;;
    3) mode=usage ;;
    4 | q | Q | exit) exit 0 ;;
    *) echo "Please type 1, 2, 3 or 4."; continue ;;
  esac
  echo
  problems=0
  run_mode
done
