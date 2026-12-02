#!/usr/bin/env bash
# Copy maintained source to GenAI-ECE. Datasets are transferred separately.
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
HOST=${GENAI_HOST:-rk32245@genai1.ece.utexas.edu}
DEST=${GENAI_REPO:-/home/rk32245/wireless-simulation}
ssh "$HOST" "mkdir -p '$DEST'"
rsync -az \
  --exclude .git --exclude ns-3-dev --exclude results --exclude local \
  --exclude artifacts --exclude .venv --exclude __pycache__ \
  --exclude 'codex-session-*' --exclude '*.tar*' \
  "$ROOT/" "$HOST:$DEST/"
echo "source synchronized to $HOST:$DEST"
