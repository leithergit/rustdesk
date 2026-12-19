#!/usr/bin/env bash
# Replays the low-bandwidth commits onto a new upstream RustDesk release tag.
#
#   automerge.sh [TAG]
#
# TAG defaults to the newest upstream release tag (x.y.z). The commits come from the newest
# lowbw branch on $REMOTE (lowbw-<x.y.z> or lowbw-grayscale-<x.y.z>): every commit between
# its base tag and its tip, except the "CI:" commit, which is generated again from the new
# tag's flutter-build.yml. The result is branch lowbw-<TAG>.
#
# Env: UPSTREAM (default the official repo), REMOTE (default origin), PUSH=1 to push the
# branch, REPORT=<file> for a markdown report on failure, GEN=<generator path>.
# Exit: 0 done or nothing to do, 2 conflict, 3 workflow generation failed, 1 other error.
# Tags are fetched into refs/upstream-tags/* and never pushed (a pushed tag would start
# upstream's release workflows on the fork).
set -euo pipefail

UPSTREAM=${UPSTREAM:-https://github.com/rustdesk/rustdesk.git}
REMOTE=${REMOTE:-origin}
REPORT=${REPORT:-/dev/null}
here=$(cd "$(dirname "$0")" && pwd)
GEN=${GEN:-$here/gen_build_workflow.py}
out() { if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "$1" >> "$GITHUB_OUTPUT"; fi; }
semver='[0-9]+\.[0-9]+\.[0-9]+'

git fetch --no-tags -q "$UPSTREAM" '+refs/tags/*:refs/upstream-tags/*'
git fetch -q --prune "$REMOTE" "+refs/heads/lowbw-*:refs/remotes/$REMOTE/lowbw-*"

tag=${1:-}
if [ -z "$tag" ]; then
  tag=$(git for-each-ref --format='%(refname:strip=2)' refs/upstream-tags \
        | grep -E "^${semver}\$" | sort -V | tail -1)
fi
git rev-parse -q --verify "refs/upstream-tags/$tag^{commit}" >/dev/null \
  || { echo "upstream has no tag $tag"; exit 1; }
target="lowbw-$tag"
out "tag=$tag"
out "branch=$target"

# newest existing lowbw branch and its base version
src=$(git for-each-ref --format='%(refname:strip=3)' "refs/remotes/$REMOTE/" \
      | grep -E "^lowbw-(grayscale-)?${semver}\$" \
      | awk '{v=$0; sub(/^lowbw-(grayscale-)?/, "", v); print v, $0}' | sort -V -k1,1 | tail -1)
[ -n "$src" ] || { echo "no lowbw-<version> branch on $REMOTE"; exit 1; }
src_ver=${src%% *}; src_branch=${src#* }
echo "newest upstream release: $tag; newest lowbw branch: $src_branch (base $src_ver)"

if git rev-parse -q --verify "refs/remotes/$REMOTE/$target" >/dev/null; then
  echo "$target already exists, nothing to do"; out "result=exists"; exit 0
fi
if [ "$(printf '%s\n%s\n' "$src_ver" "$tag" | sort -V | tail -1)" = "$src_ver" ]; then
  echo "$tag is not newer than $src_ver, nothing to do"; out "result=up-to-date"; exit 0
fi

base="refs/upstream-tags/$src_ver"
git rev-parse -q --verify "$base^{commit}" >/dev/null || { echo "upstream has no tag $src_ver"; exit 1; }
mapfile -t commits < <(git rev-list --reverse --no-merges "$base..refs/remotes/$REMOTE/$src_branch")
picks=()
for c in "${commits[@]}"; do
  case "$(git log -1 --format=%s "$c")" in CI:*) ;; *) picks+=("$c") ;; esac
done
[ ${#picks[@]} -gt 0 ] || { echo "no commits to replay on $src_branch"; exit 1; }
echo "replaying ${#picks[@]} commit(s) from $src_branch onto $tag"

git checkout -q -B "$target" "refs/upstream-tags/$tag^{commit}"
for c in "${picks[@]}"; do
  subj=$(git log -1 --format=%s "$c")
  if ! git cherry-pick "$c" >/tmp/lowbw-pick.log 2>&1; then
    files=$(git diff --name-only --diff-filter=U)
    if [ -z "$files" ] && git diff --quiet HEAD; then
      # already in upstream: nothing left to apply
      git cherry-pick --skip; echo "  skipped (already upstream): $subj"; continue
    fi
    git cherry-pick --abort || true
    {
      echo "Replaying the low-bandwidth commits from \`$src_branch\` onto upstream \`$tag\` stopped at a conflict."
      echo
      echo "Commit: \`$(git rev-parse --short "$c")\` $subj"
      echo
      echo "Conflicting files:"
      echo "$files" | sed 's/^/- `/; s/$/`/'
      echo
      echo "To fix by hand:"
      echo '```'
      echo "git fetch https://github.com/rustdesk/rustdesk.git tag $tag"
      echo "git checkout -b $target $tag"
      echo "git cherry-pick ${picks[*]}"
      echo "# resolve, git cherry-pick --continue, then:"
      echo "git show origin/master:.github/lowbw/gen_build_workflow.py > /tmp/gen.py"
      echo "python3 /tmp/gen.py .github/workflows/flutter-build.yml .github/workflows/lowbw-build.yml"
      echo "git add .github/workflows/lowbw-build.yml && git commit -m 'CI: lowbw build'"
      echo "git push origin $target   # starts the Windows / macOS arm64 / Ubuntu builds"
      echo '```'
    } > "$REPORT"
    echo "conflict in: $files"; out "result=conflict"; exit 2
  fi
  echo "  ok: $subj"
done

if ! python3 "$GEN" .github/workflows/flutter-build.yml .github/workflows/lowbw-build.yml >/tmp/lowbw-gen.log 2>&1; then
  { echo "The commits replayed cleanly onto \`$tag\`, but generating lowbw-build.yml from its flutter-build.yml failed:"
    echo; echo '```'; tail -30 /tmp/lowbw-gen.log; echo '```'; } > "$REPORT"
  cat /tmp/lowbw-gen.log; out "result=gen-failed"; exit 3
fi
cat /tmp/lowbw-gen.log
git add .github/workflows/lowbw-build.yml
git commit -q -m "CI: Windows x64, macOS arm64 and Ubuntu Flutter builds of this branch (unsigned, as Actions artifacts)

Generated from flutter-build.yml of $tag by .github/lowbw/gen_build_workflow.py."
git log --oneline "refs/upstream-tags/$tag^{commit}..HEAD"

if [ "${PUSH:-0}" = 1 ]; then
  git push "$REMOTE" "refs/heads/$target:refs/heads/$target"
fi
out "result=pushed"
