# Shared by the deploy scripts. Run them from anywhere on the Mac; they find the repo themselves.
set -euo pipefail
export AWS_PAGER=""   # print AWS CLI output straight to the terminal, never into a pager
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF="$REPO/deploy/terraform"

tf_out() { terraform -chdir="$TF" output -raw "$1"; }

need() {
  for tool in "$@"; do
    command -v "$tool" >/dev/null || { echo "missing: $tool (install it on the Mac first)" >&2; exit 1; }
  done
}

load_outputs() {
  REGION="$(tf_out region)"
  INSTANCE="$(tf_out instance_id)"
  BUCKET="$(tf_out bundle_bucket)"
}

# Run one command on the server through SSM Run Command (no SSH) and print its output.
on_server() {
  local cmd="$1" id status
  id="$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE" \
        --document-name AWS-RunShellScript --comment "pipeline-watcher: ${cmd:0:80}" \
        --parameters "$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]], "executionTimeout": ["1200"]}))' "$cmd")" \
        --query Command.CommandId --output text)"
  echo "running on the server: $cmd (command $id)"
  while :; do
    status="$(aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
              --query Status --output text 2>/dev/null || echo Pending)"
    case "$status" in Pending|InProgress|Delayed) sleep 5 ;; *) break ;; esac
  done
  aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
    --query '[StandardOutputContent, StandardErrorContent]' --output text
  echo "status: $status"
  [ "$status" = "Success" ]
}
