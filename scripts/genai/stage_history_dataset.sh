#!/usr/bin/env bash
# Relay one finalized longer-history window dataset from TACC to GenAI.
set -euo pipefail
if (($# != 2)); then
  echo 'Usage: stage_history_dataset.sh minrtt|fixed10ms 20|50' >&2
  exit 2
fi
MODE=$1 CONTEXT=$2
case $MODE in minrtt|fixed10ms) ;; *) exit 2 ;; esac
case $CONTEXT in 20|50) ;; *) exit 2 ;; esac
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
TACC_HOST=${TACC_HOST:-tacc-ls6}
GENAI_HOST=${GENAI_HOST:-rk32245@genai1.ece.utexas.edu}
SOURCE=/scratch/12054/rishikavk/wireless-simulation/history-study/$MODE/windows-c$CONTEXT-p10
CACHE=$ROOT/local/genai-stage/history-study/$MODE/windows-c$CONTEXT-p10
DEST=/ssd1/rk32245/datasets/history-study/$MODE/windows-c$CONTEXT-p10
ssh "$TACC_HOST" "test -f '$SOURCE/post-complete.json' && test -f '$SOURCE/training-input-stats.json'"
mkdir -p "$CACHE"
rsync -a --partial "$TACC_HOST:$SOURCE/" "$CACHE/"
test -f "$CACHE/dataset-index.json" && test -f "$CACHE/post-complete.json"
if [[ $MODE == minrtt ]]; then
  ORIGINAL=$ROOT/local/unum-full-20261109/dataset-16g
else
  ORIGINAL=$ROOT/local/unum-full-20261109/fixed-10ms-study/dataset-10ms
fi
python3 "$ROOT/scripts/dataset/validate_history_extension.py" \
  --dataset "$CACHE" --source "$ORIGINAL" --context "$CONTEXT" \
  --features "$ROOT/local/unum-full-20261109/nonconstant-features.json"
ssh "$GENAI_HOST" "mkdir -p '$DEST'"
rsync -a --partial "$CACHE/" "$GENAI_HOST:$DEST/"
ssh "$GENAI_HOST" "test -f '$DEST/dataset-index.json' && test -f '$DEST/post-complete.json' && test -f '$DEST/training-input-stats.json'"
echo "staged $DEST"
