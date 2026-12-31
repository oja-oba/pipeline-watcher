#!/bin/bash
# Copy the files listed in release/manifest.txt into a new, empty folder and check the copy.
#   release/export.sh ../pipeline-watcher-public
# The copy is what gets published. Your working folder, with its data and secrets, is never pushed.
set -euo pipefail
target="${1:?usage: release/export.sh <empty target folder>}"
# Resolve the target from where you ran the command, before moving to the repo root.
case "$target" in /*) ;; *) target="$PWD/$target" ;; esac
cd "$(dirname "$0")/.."
repo="$PWD"
target="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$target")"
case "$target/" in "$repo"/*) echo "refusing: the target must be outside the repo ($repo)"; exit 1 ;; esac
if [ -e "$target" ] && [ -n "$(ls -A "$target" 2>/dev/null | grep -v '^\.git$')" ]; then
  echo "refusing: $target is not empty (a .git folder alone is fine)"; exit 1
fi
mkdir -p "$target"
shopt -s nullglob
while IFS= read -r line; do
  line="${line%%#*}"; line="$(echo "$line" | xargs)"; [ -z "$line" ] && continue
  for path in $line; do
    if [ -d "$path" ]; then
      mkdir -p "$target/$path"
      (cd "$path" && find . -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 |
        while IFS= read -r -d '' f; do mkdir -p "$target/$path/$(dirname "$f")"; cp -p "$f" "$target/$path/$f"; done)
    elif [ -f "$path" ]; then
      mkdir -p "$target/$(dirname "$path")"; cp -p "$path" "$target/$path"
    else
      echo "missing from the manifest: $path"; exit 1
    fi
  done
done < release/manifest.txt
python3 release/check_release.py "$target"
echo "exported to $target"
