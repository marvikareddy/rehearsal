#!/bin/bash
set -euo pipefail
apt-get update
apt-get install -y docker.io docker-compose-v2 git openssl
git clone --depth 1 "${repository}" /opt/rehearsal
cd /opt/rehearsal
umask 077
cat > .env <<ENV
REHEARSAL_JWT_SECRET=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 24)
GRAFANA_PASSWORD=$(openssl rand -hex 16)
SITE_ADDRESS=${domain}
PUBLIC_ORIGIN=https://${domain}
ENV
docker compose up -d --build
