#!/usr/bin/env bash
# Is a change documentation only? Reads changed paths, NUL-separated, on stdin
# (`git diff --no-renames --name-only -z A B | bash scripts/check_docs_only_paths.sh`),
# prints each path outside the documentation allowlist and exits 1 if there is
# any, or if there are no paths at all. Exits 0 only for a non-empty change
# made entirely of documentation.
#
# A documentation publication updates the docs site and the README between
# releases, with no image and no tag. It must not ship code, so everything it
# changes is on this list. The docs site's workflow (.github/workflows/docs.yml)
# runs this check on a push to main, using the copy from the commit BEFORE the
# push, so a push cannot widen its own allowlist.
#
# The list, and why each entry is safe without a release:
#   README.md, DESIGN.md     prose.
#   docs/src/, docs/public/  the site's pages, components, styles and images;
#                            the site is built from them and nothing else ships.
#   docs/astro.config.mjs    the site's sidebar and settings; a new page needs it.
#   purser/mcp/docs_index.json
#                            generated from docs/src/content/docs (the CI drift
#                            check fails without it); the running app reads
#                            the copy in its image, which only a release changes.
# Not on it, on purpose:
#   docs/src/content/docs/reference/mcp-tools.md
#                            generated from the code's tool catalog: a change
#                            to it means the tools changed, which is a release.
#   docs/package.json, docs/package-lock.json, docs/scripts/
#                            the site's toolchain and dependencies wait for a
#                            release, with the rest of the dependencies.
set -euo pipefail

allowed() {
  case $1 in
    docs/src/content/docs/reference/mcp-tools.md) return 1 ;;
    README.md | DESIGN.md | docs/astro.config.mjs | purser/mcp/docs_index.json) return 0 ;;
    docs/src/* | docs/public/*) return 0 ;;
    *) return 1 ;;
  esac
}

count=0
outside=0
while IFS= read -r -d '' path || [ -n "$path" ]; do
  count=$((count + 1))
  if ! allowed "$path"; then
    echo "not documentation: $path"
    outside=$((outside + 1))
  fi
done

if [ "$count" -eq 0 ]; then
  echo "no changed paths"
  exit 1
fi
[ "$outside" -eq 0 ]
