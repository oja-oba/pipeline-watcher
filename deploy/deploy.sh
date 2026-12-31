#!/bin/bash
# Packs the code on this Mac (no secrets, no data), uploads it to the private bundle bucket, and tells
# the server to rebuild and restart the containers. Safe to run again after every code change.
source "$(dirname "$0")/lib.sh"
need aws terraform tar
load_outputs

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
cd "$REPO"
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -czf "$tmp/bundle.tar.gz" \
  --exclude='./.env' --exclude='./.env.*' --exclude='./.venv' --exclude='./.git' \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='./.pytest_cache' \
  --exclude='*.db' --exclude='*.db-journal' --exclude='*.lock' \
  --exclude='./data' --exclude='./memory/notes' --exclude='./memory/progress' \
  --exclude='./memory/instructions.md' --exclude='./memory/index.md' --exclude='./memory/reported.md' \
  --exclude='./deploy/terraform/.terraform' \
  --exclude='./deploy/terraform/*.tfstate*' --exclude='./deploy/terraform/terraform.tfvars' \
  --exclude='./deploy/terraform/.terraform.lock.hcl' \
  .
# Never ship a secret: stop if anything secret-looking made it into the bundle.
if tar -tzf "$tmp/bundle.tar.gz" | grep -E '(^|/)\.env(\.ci)?$|\.tfstate|watcher\.db'; then
  echo "refusing: the bundle above contains a secret or data file" >&2; exit 1
fi
echo "bundle: $(du -h "$tmp/bundle.tar.gz" | cut -f1)"
aws s3 cp --region "$REGION" --only-show-errors "$tmp/bundle.tar.gz" "s3://$BUCKET/bundle.tar.gz"
on_server /usr/local/bin/pw-update
echo "Deployed. Webhook URLs: $(tf_out github_webhook_url)  $(tf_out gitlab_webhook_url)"
