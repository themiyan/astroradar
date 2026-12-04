#!/usr/bin/env bash
# Keep the SQLite database between GitHub Actions runs.
#
# The file is stored as an asset on a release tagged "astroradar-state":
#   astroradar-latest.db.gz      the current database
#   astroradar-YYYYMMDD.db.gz    dated backups, the newest KEEP of them
#
# Usage: scripts/state.sh restore | save
# Needs the GitHub CLI and a token with contents:write (GH_TOKEN).
#
# Safety: "save" refuses to run unless "restore" finished cleanly in the same
# job, and refuses to replace the stored database with a much smaller one.
# Either guard would otherwise let a failed download wipe the history.

set -euo pipefail

TAG="${ASTRORADAR_STATE_TAG:-astroradar-state}"
DB="${ASTRORADAR_DB_PATH:-data/astroradar.db}"
KEEP="${ASTRORADAR_STATE_KEEP:-14}"
LATEST="astroradar-latest.db.gz"
MARKER="$(dirname "$DB")/.state-restored"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

asset_names() {
  gh release view "$TAG" --json assets --jq '.assets[].name'
}

restore() {
  mkdir -p "$(dirname "$DB")"
  rm -f "$MARKER"

  if ! gh release view "$TAG" >/dev/null 2>&1; then
    echo "No state release yet: creating $TAG."
    gh release create "$TAG" --title "AstroRadar state" --latest=false \
      --notes "Database snapshots written by the daily workflow. Do not delete."
  fi

  # Read the list fully before searching it: under pipefail, a search that
  # exits early could make a present asset look absent.
  local names source
  names="$(asset_names)"
  if grep -qx "$LATEST" <<<"$names"; then
    source="$LATEST"
  else
    # "latest" can be missing if an earlier save was interrupted while
    # replacing it. The newest dated backup is then the database.
    source="$({ grep -E '^astroradar-[0-9]{8}\.db\.gz$' <<<"$names" || true; } | sort -r | head -n 1)"
  fi

  if [[ -n "$source" ]]; then
    gh release download "$TAG" --pattern "$source" --dir "$WORK" --clobber
    gunzip -c "$WORK/$source" > "$DB"
    echo "Restored $(du -h "$DB" | cut -f1) database from $source."
    wc -c < "$WORK/$source" | tr -d ' ' > "$MARKER"
  else
    echo "No stored database: starting fresh."
    echo 0 > "$MARKER"
  fi
}

save() {
  if [[ ! -f "$MARKER" ]]; then
    echo "Restore did not complete in this job: refusing to overwrite stored state." >&2
    exit 1
  fi
  if [[ ! -s "$DB" ]]; then
    echo "No database at $DB: nothing to save." >&2
    exit 1
  fi

  local dated previous current
  dated="astroradar-$(date -u +%Y%m%d).db.gz"
  gzip -c "$DB" > "$WORK/$LATEST"
  cp "$WORK/$LATEST" "$WORK/$dated"

  previous="$(cat "$MARKER")"
  current="$(wc -c < "$WORK/$LATEST" | tr -d ' ')"
  if [[ "${ASTRORADAR_STATE_FORCE:-0}" != "1" && "$previous" -gt 0 && $((current * 2)) -lt "$previous" ]]; then
    echo "New database (${current} bytes) is under half the stored one (${previous} bytes)." >&2
    echo "Refusing to replace it. Set ASTRORADAR_STATE_FORCE=1 to override." >&2
    exit 1
  fi

  # Dated copy first, so a failure while replacing "latest" still leaves a backup.
  gh release upload "$TAG" "$WORK/$dated" --clobber
  gh release upload "$TAG" "$WORK/$LATEST" --clobber
  echo "Saved ${current} bytes to release $TAG."

  # Prune old dated backups, keeping the newest $KEEP.
  local names old
  names="$(asset_names)"
  { grep -E '^astroradar-[0-9]{8}\.db\.gz$' <<<"$names" || true; } | sort -r |
    tail -n +"$((KEEP + 1))" |
    while read -r old; do
      gh release delete-asset "$TAG" "$old" --yes
      echo "Pruned $old."
    done
}

case "${1:-}" in
  restore) restore ;;
  save) save ;;
  *) echo "Usage: $0 restore|save" >&2; exit 2 ;;
esac
