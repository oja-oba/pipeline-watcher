#!/bin/bash
# Copies your .env and .env.ci into SSM Parameter Store as encrypted SecureString values.
#   .env     -> /pipeline-watcher/app/<KEY>   (handler, worker, proxy settings)
#   .env.ci  -> /pipeline-watcher/ci/<KEY>    (CI tokens: only the proxy container gets these)
# Prints key names only, never values. Values go to AWS through a private temp file, not the command line.
# Run again after you change either file, then deploy/deploy.sh to apply.
source "$(dirname "$0")/lib.sh"
need aws terraform
load_outputs
PREFIX="/pipeline-watcher"

# Settings the server sets itself (paths inside the containers), and tokens that must never be under app/.
SKIP_APP="^(DB_PATH|DECISION_LOG_DIR|MEMORY_DIR|CI_PROXY_URL|CI_PROXY_HOST|CI_PROXY_PORT|GITHUB_TOKEN|GITLAB_TOKEN)$"

tmp="$(mktemp -d)"; chmod 700 "$tmp"; trap 'rm -rf "$tmp"' EXIT

put() {  # put <file> <ssm path> <skip regex or empty>
  local file="$1" path="$2" skip="$3" count=0 line key value
  [ -f "$file" ] || { echo "not found: $file" >&2; exit 1; }
  while IFS= read -r line || [ -n "$line" ]; do
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
    key="${BASH_REMATCH[2]}"; value="${BASH_REMATCH[3]}"
    [ -n "$skip" ] && [[ "$key" =~ $skip ]] && { echo "  skipped $key"; continue; }
    value="${value%\"}"; value="${value#\"}"; value="${value%\'}"; value="${value#\'}"
    [ -z "$value" ] && { echo "  skipped $key (empty)"; continue; }
    printf '%s' "$value" > "$tmp/v"
    aws ssm put-parameter --region "$REGION" --name "$path/$key" --type SecureString \
      --value "file://$tmp/v" --overwrite >/dev/null
    echo "  saved $path/$key"; count=$((count + 1))
  done < "$file"
  echo "$count value(s) under $path"
}

echo "From .env:";    put "$REPO/.env"    "$PREFIX/app" "$SKIP_APP"
echo "From .env.ci:"; put "$REPO/.env.ci" "$PREFIX/ci"  ""
echo "Done. Apply them with: deploy/deploy.sh"
