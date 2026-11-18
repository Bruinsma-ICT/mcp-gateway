#!/usr/bin/env bash
# Store an installation's settings as GitHub variables of an environment.
#
#   ./scripts/set-settings.sh <staging|production> <owner/repo> <settings-file>
#
# The settings file has KEY=value lines (see infra/settings.example.env). Keep it outside the repository.
# A key with an empty value is removed from GitHub, so its default applies again.
# The next deployment (push to main, a release tag, or Actions -> Deploy -> Run workflow) uses the new values.
set -euo pipefail

usage() { echo "Usage: $0 <staging|production> <owner/repo> <settings-file>"; exit 1; }
ENV_NAME="${1:-}"; REPO="${2:-}"; FILE="${3:-}"
[[ "$ENV_NAME" == "staging" || "$ENV_NAME" == "production" ]] || usage
[[ "$REPO" == */* && -f "$FILE" ]] || usage
command -v gh >/dev/null && gh auth status >/dev/null 2>&1 || { echo "Log in to GitHub first: gh auth login"; exit 1; }

gh api -X PUT "repos/${REPO}/environments/${ENV_NAME}" >/dev/null
existing=$(gh variable list --env "$ENV_NAME" --repo "$REPO" --json name -q '.[].name' 2>/dev/null || true)

set_count=0; removed=0; line_no=0
while IFS= read -r line || [[ -n "$line" ]]; do
  line_no=$((line_no + 1))
  line="${line%$'\r'}"
  [[ -z "${line//[[:space:]]/}" || "$line" =~ ^[[:space:]]*# ]] && continue
  if [[ ! "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]]; then
    echo "  line $line_no skipped: not KEY=value"; continue
  fi
  key="${BASH_REMATCH[1]}"; value="${BASH_REMATCH[2]}"
  if [[ "$key" == GITHUB_* ]]; then
    echo "  $key skipped: GitHub does not allow names starting with GITHUB_"; continue
  fi
  if [[ -z "$value" ]]; then
    if grep -qx "$key" <<<"$existing"; then
      gh variable delete "$key" --env "$ENV_NAME" --repo "$REPO" >/dev/null && removed=$((removed + 1))
      echo "  $key removed (default applies)"
    fi
    continue
  fi
  printf '%s' "$value" | gh variable set "$key" --env "$ENV_NAME" --repo "$REPO" >/dev/null
  set_count=$((set_count + 1))
  shown="$value"; (( ${#shown} > 60 )) && shown="${shown:0:57}..."
  echo "  $key = $shown"
done < "$FILE"

echo
echo "Done: $set_count set, $removed removed in GitHub environment '$ENV_NAME' of $REPO."
echo "The next deployment uses them (Actions -> Deploy -> Run workflow, or a push to main for staging)."
