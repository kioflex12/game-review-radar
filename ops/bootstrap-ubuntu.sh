#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run the bootstrap with sudo." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -o Acquire::Retries=3
apt-get install -y --no-install-recommends docker.io docker-compose-v2 ca-certificates git
systemctl enable --now docker
install -d -m 0750 /opt/game-review-radar

docker --version
docker compose version
systemctl is-active docker
