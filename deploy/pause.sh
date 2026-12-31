#!/bin/bash
# Pause or resume the watcher server (stops and starts the EC2 instance).
#   deploy/pause.sh pause    stop the server: no alerts until you resume
#   deploy/pause.sh resume   start it again and wait until the watcher answers
#   deploy/pause.sh status   show whether it is running
#
# While paused: failures are NOT seen and are not caught up later; Telegram taps wait at Telegram
# (up to 24 h) and are handled after resume. The address, data, secrets and certificate are kept.
# Compute stops costing money; the disk and the public IP still cost about 6 USD a month.
source "$(dirname "$0")/lib.sh"
need aws terraform
load_outputs
DOMAIN="$(tf_out domain)"

state() {
  aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE" \
    --query 'Reservations[0].Instances[0].State.Name' --output text
}

case "${1:-status}" in
  pause)
    echo "Pausing $INSTANCE. No pipeline failures will be seen until you resume."
    aws ec2 stop-instances --region "$REGION" --instance-ids "$INSTANCE" >/dev/null
    aws ec2 wait instance-stopped --region "$REGION" --instance-ids "$INSTANCE"
    echo "Paused (state: $(state)). Resume with: deploy/pause.sh resume"
    ;;
  resume)
    echo "Starting $INSTANCE..."
    aws ec2 start-instances --region "$REGION" --instance-ids "$INSTANCE" >/dev/null
    aws ec2 wait instance-running --region "$REGION" --instance-ids "$INSTANCE"
    echo "Running. Waiting for the containers to answer on https://$DOMAIN/healthz ..."
    for _ in $(seq 1 36); do
      if curl -fsS --max-time 5 "https://$DOMAIN/healthz" >/dev/null 2>&1; then
        echo "Watcher is back: https://$DOMAIN/healthz answers."
        echo "Check GitLab: Settings > Webhooks. GitLab can switch off a webhook that kept failing while paused."
        exit 0
      fi
      sleep 5
    done
    echo "The server is running but the watcher has not answered after 3 minutes." >&2
    echo "Look with: deploy/server.sh \"cd /opt/pipeline-watcher/app/deploy && docker compose -p pipeline-watcher ps\"" >&2
    exit 1
    ;;
  status)
    echo "Server $INSTANCE: $(state)"
    if curl -fsS --max-time 5 "https://$DOMAIN/healthz" >/dev/null 2>&1; then echo "Watcher: answering"; else echo "Watcher: not answering"; fi
    ;;
  *)
    echo "usage: deploy/pause.sh pause | resume | status" >&2; exit 1
    ;;
esac
