#!/usr/bin/env bash
# Remove old release folders. deploy.sh runs this only after the new release passed its health check
# and was marked DEPLOYED, so a problem here is a warning, never a failed deploy.
#
#   prune_releases.sh <releases dir> <keep> <current release> [<previous release>]
#
# Always kept:
#   * the current release and the previous one (the one live before this deploy);
#   * the newest <keep> folders, whatever their state (recent failed builds stay for inspection);
#   * the newest <keep> folders marked DEPLOYED: these are rollback.sh's targets, so a run of failed
#     builds can never push every rollback target out.
# Before a folder is removed its DEPLOYED marker is removed first, so a folder that is only partly
# removed can never be offered by rollback.sh.
#
# A folder that cannot be removed is reported and left in place (exit 0). Nothing here changes
# ownership or permissions: fix the cause by hand after looking at it. Exit 2 = wrong arguments.
set -uo pipefail

DIR="${1:-}"; KEEP="${2:-}"; CURRENT="${3:-}"; PREVIOUS="${4:-}"
if [[ -z "$DIR" || ! -d "$DIR" || ! "$KEEP" =~ ^[1-9][0-9]*$ || -z "$CURRENT" ]]; then
  echo "usage: prune_releases.sh <releases dir> <keep (1 or more)> <current release> [<previous release>]" >&2
  exit 2
fi
DIR="$(readlink -e -- "$DIR")"
canonical() { [[ -n "$1" ]] && readlink -e -- "$1" 2>/dev/null || true; }
CURRENT="$(canonical "$CURRENT")"
PREVIOUS="$(canonical "$PREVIOUS")"
if [[ -z "$CURRENT" || "$(dirname -- "$CURRENT")" != "$DIR" ]]; then
  echo "WARNING: the current release is not a folder in $DIR; nothing was pruned." >&2
  exit 0
fi

# Newest first. -type d without -L: a symlink is never followed or removed.
mapfile -t ALL < <(find "$DIR" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-)

declare -A KEEP_SET=()
KEEP_SET["$CURRENT"]=1
[[ -n "$PREVIOUS" ]] && KEEP_SET["$PREVIOUS"]=1
for release in "${ALL[@]:0:KEEP}"; do KEEP_SET["$release"]=1; done
live=0
for release in "${ALL[@]}"; do
  [[ -f "$release/DEPLOYED" ]] || continue
  KEEP_SET["$release"]=1
  live=$((live + 1))
  [[ $live -ge $KEEP ]] && break
done

removed=0
failed=()
for release in "${ALL[@]}"; do
  [[ -n "${KEEP_SET[$release]:-}" ]] && continue
  if [[ -e "$release/DEPLOYED" ]] && ! rm -f -- "$release/DEPLOYED" 2>/dev/null; then
    failed+=("$release (its DEPLOYED marker could not be removed, so the folder was left untouched)")
    continue
  fi
  # --one-file-system: never descend into another file system mounted inside a release folder.
  if errors="$(rm -rf --one-file-system -- "$release" 2>&1)"; then
    removed=$((removed + 1))
  else
    failed+=("$release")
    printf '%s\n' "$errors" | head -n 5 >&2
  fi
done

echo "pruned $removed old release folder(s); kept ${#KEEP_SET[@]}"
if [[ ${#failed[@]} -gt 0 ]]; then
  echo "WARNING: ${#failed[@]} old release folder(s) could not be removed. The deploy itself is not affected." >&2
  printf '  %s\n' "${failed[@]}" >&2
  echo "  These are no longer rollback targets. Check who owns the files (ls -la) before removing them by hand." >&2
fi
exit 0
