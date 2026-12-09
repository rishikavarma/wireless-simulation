#!/usr/bin/env bash
# Serial MinRTT model queue. Waits for an empty GPU; each model runs on one GPU.
set -euo pipefail

if (($# != 2)); then
  echo 'Usage: queue_1505_models.sh ABSOLUTE_DATASET OUTPUT_ROOT' >&2
  exit 2
fi
dataset=$1 output=$2
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
models=(transformer:absolute transformer:delta transformer:delta-bucket
        mlp:absolute lstm:absolute)

for mode in smoke full; do
  for model in "${models[@]}"; do
    while true; do
      echo "$(date -u +'%Y-%m-%d %H:%M:%S UTC') starting $mode $model" 
      if bash "$root/scripts/genai/wait_for_gpu.sh" \
          --gpu auto --max-wait-minutes 2880 --poll-seconds 120 \
          --dataset "$dataset" --output "$output" --mode "$mode" --model "$model"; then
        break
      else
        status=$?
        if (( status != 124 )); then
          echo "$mode $model stopped with exit $status" >&2
          exit "$status"
        fi
        echo "$mode $model reached its time cap; resuming its checkpoint" >&2
      fi
    done
  done
done
echo 'all five MinRTT model variants complete'
