#!/bin/bash
# One time: copies this Mac's watcher.db, data/ and memory/ to the server's data volume.
# Stop the handler, worker and proxy on the Mac first, or the copy can be half-written and
# two workers would answer the same Telegram taps. The server refuses a second migration.
source "$(dirname "$0")/lib.sh"
need aws terraform tar
load_outputs
cd "$REPO"

if pgrep -f "inbox.worker|inbox.handler|proxy.ci_proxy" >/dev/null; then
  echo "The watcher is still running on this Mac:" >&2
  pgrep -fl "inbox.worker|inbox.handler|proxy.ci_proxy" >&2
  echo "Stop it (Ctrl+C in each terminal), then run this again." >&2; exit 1
fi
[ -f watcher.db ] || { echo "no watcher.db here: nothing to migrate" >&2; exit 1; }
[ -e watcher.db-journal ] && { echo "watcher.db-journal exists: start and stop the worker once, then retry" >&2; exit 1; }

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -czf "$tmp/data.tar.gz" --exclude='*.lock' watcher.db data memory
echo "data: $(du -h "$tmp/data.tar.gz" | cut -f1)"
aws s3 cp --region "$REGION" --only-show-errors "$tmp/data.tar.gz" "s3://$BUCKET/migrate/data.tar.gz"
if on_server /usr/local/bin/pw-migrate; then
  aws s3 rm --region "$REGION" --only-show-errors "s3://$BUCKET/migrate/data.tar.gz"
  echo "Migrated. The copy in S3 is deleted; the Mac keeps its own as a backup."
fi
