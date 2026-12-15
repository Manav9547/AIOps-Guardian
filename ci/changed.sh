#!/usr/bin/env bash
# Which releases does this build deploy? (commit 39)
#
#   ci/changed.sh <base commit>      prints:  booking=true|false
#                                             guardian=true|false
#
# Files changed between <base> (Jenkins: the last successful build's commit)
# and HEAD decide:
#   guardian  guardian/**, helm/guardian/** or ml/** changed (ml/ holds the
#             data and code of the model baked into its image, commit 48)
#   booking   anything else changed, except docs (docs/**, *.md), so a
#             guardian-only commit never redeploys booking or moves its
#             aiops/deployed-at stamp (which the bad-release rule reads)
# No usable base (first build, rewritten history, manual run without one):
# both are true, the safe default.
set -euo pipefail

base=${1:-}
if [ -z "$base" ] || ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "changed.sh: no base commit (${base:-none}), deploying both" >&2
  printf 'booking=true\nguardian=true\n'
  exit 0
fi

files=$(git diff --name-only "$base" HEAD)
if [ -z "$files" ]; then
  # Same commit built again (e.g. "Build Now"): redeploy both, as asked.
  echo "changed.sh: no changes since $base, deploying both" >&2
  printf 'booking=true\nguardian=true\n'
  exit 0
fi

guardian=false
booking=false
while IFS= read -r f; do
  case "$f" in
    guardian/* | helm/guardian/* | ml/*) guardian=true ;;
    docs/* | *.md) ;;
    *) booking=true ;;
  esac
done <<<"$files"

echo "changed.sh: $(wc -l <<<"$files") files since ${base:0:12}: booking=$booking guardian=$guardian" >&2
printf 'booking=%s\nguardian=%s\n' "$booking" "$guardian"
