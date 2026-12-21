#!/usr/bin/env bash
# Prints the CHANGELOG.md section of one version, and fails if there is none:
#   scripts/release-notes.sh 0.1.1
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

notes=$(awk -v heading="## $1" '
  $0 == heading { found = 1; next }
  found && /^## / { exit }
  found { print }
' CHANGELOG.md)

[ -n "${notes//[[:space:]]/}" ] || { echo "CHANGELOG.md has no section for $1" >&2; exit 1; }
printf '%s\n' "$notes"
