#!/bin/bash
# Runs one command on the server through SSM Run Command (no SSH) and prints its output.
#   deploy/server.sh "sudo docker ps"
# For a long output, pipe it through tail on the server: SSM returns only the first part of it.
source "$(dirname "$0")/lib.sh"
need aws terraform
load_outputs
[ $# -eq 1 ] || { echo 'usage: deploy/server.sh "<command>"' >&2; exit 1; }
on_server "$1"
