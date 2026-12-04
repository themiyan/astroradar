#!/usr/bin/env bash
# Publish a digest as a GitHub issue (which also emails it to repository
# watchers) and as the workflow run summary.
#
# Usage: scripts/publish_digest.sh YYYY-MM-DD path/to/digest.md
# A second run for the same date updates the existing issue instead of
# opening another one.

set -euo pipefail

DATE="${1:?digest date required}"
FILE="${2:?digest file required}"
TITLE="Radar · ${DATE}"
LABEL="digest"
LIMIT=60000   # GitHub rejects issue bodies above 65,536 characters

BODY="$(mktemp)"
trap 'rm -f "$BODY"' EXIT
head -c "$LIMIT" "$FILE" > "$BODY"
if [[ "$(wc -c < "$FILE")" -gt "$LIMIT" ]]; then
  printf '\n\n_Truncated. The full digest is attached to the workflow run._\n' >> "$BODY"
fi

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  cat "$BODY" >> "$GITHUB_STEP_SUMMARY"
fi

gh label create "$LABEL" --color 1f6feb --description "Daily AstroRadar digest" --force >/dev/null

matches="$(gh issue list --label "$LABEL" --state all --search "\"${TITLE}\" in:title" \
  --json number,title --jq ".[] | select(.title == \"${TITLE}\") | .number")"
existing="$(head -n 1 <<<"$matches")"

if [[ -n "$existing" ]]; then
  gh issue edit "$existing" --body-file "$BODY" >/dev/null
  echo "Updated issue #${existing}."
else
  gh issue create --title "$TITLE" --label "$LABEL" --body-file "$BODY"
fi
