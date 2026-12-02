#!/usr/bin/env bash
# Launch exactly one delta-target model on one GenAI GPU.
set -euo pipefail
if (($# < 4 || $# > 5)); then
  echo 'Usage: history_train.sh minrtt|fixed10ms 20|50 transformer GPU_ID [smoke|full]' >&2
  exit 2
fi
TOKEN_MODE=$1 CONTEXT=$2 ARCH=$3 GPU_ID=$4 MODE=${5:-full}
case $TOKEN_MODE in minrtt|fixed10ms) ;; *) exit 2 ;; esac
case $CONTEXT in 20|50) ;; *) exit 2 ;; esac
case $ARCH in transformer) ;; *) exit 2 ;; esac
case $MODE in smoke|full) ;; *) exit 2 ;; esac
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
BASE=/ssd1/rk32245/datasets/history-study
DATASET=$BASE/$TOKEN_MODE/windows-c$CONTEXT-p10
OUTPUT=/ssd1/rk32245/models/history-study/$TOKEN_MODE-c$CONTEXT-p10
FEATURES=$ROOT/local/unum-full-20261109/nonconstant-features.json
exec bash "$ROOT/scripts/genai/train.sh" \
  --dataset "$DATASET" --output "$OUTPUT" --gpu "$GPU_ID" \
  --mode "$MODE" --model "$ARCH:delta" --bucket-features "$FEATURES"
