#!/usr/bin/env bash
# fetch.sh run RUN PATTERN DIR     artifacts of another run whose names match PATTERN
# fetch.sh artifact ID DIR         one artifact by its id (a single API call)
# The workflow token has a small hourly API quota that every job of the repository shares.  When it is used
# up this waits for the next window, since going on without the base objects would recompile everything.
set -u
kind=$1; shift
for try in $(seq 1 24); do
  if [ "$kind" = artifact ]; then
    mkdir -p "$2"
    if gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/$1/zip" > "$2/a.zip" 2> "$RUNNER_TEMP/fetch.err" \
        && unzip -q -o "$2/a.zip" -d "$2"; then
      rm -f "$2/a.zip"; ls -la "$2"; exit 0
    fi
    rm -f "$2/a.zip"
  else
    if gh run download "$1" --repo "$GITHUB_REPOSITORY" --pattern "$2" --dir "$3" 2> "$RUNNER_TEMP/fetch.err"; then exit 0; fi
    if grep -qi 'no artifact matches\|no valid artifacts' "$RUNNER_TEMP/fetch.err"; then echo "run $1 has no $2"; exit 0; fi
  fi
  head -c 300 "$RUNNER_TEMP/fetch.err"; echo
  if grep -qi 'rate limit' "$RUNNER_TEMP/fetch.err"; then
    # wait for the start of the next quota window (asking for the limits is free), then a few seconds more
    reset=$(gh api rate_limit --jq '.resources.core.reset' 2>/dev/null || echo 0)
    w=$((reset - $(date +%s) + 2 + RANDOM % 8))
    if [ "$w" -lt 5 ] || [ "$w" -gt 3700 ]; then w=$((150 + RANDOM % 90)); fi
    echo "API quota used up, waiting $w s (try $try)"; sleep "$w"
  else
    sleep 20
    if [ "$try" -ge 4 ]; then break; fi
  fi
done
echo "could not fetch: $kind $*"
exit 1
