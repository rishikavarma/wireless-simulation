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
if [[ -n ${MODEL_SPECS:-} ]]; then
  IFS=, read -r -a models <<< "$MODEL_SPECS"
  ((${#models[@]} > 0)) || { echo 'MODEL_SPECS is empty' >&2; exit 2; }
  for model in "${models[@]}"; do
    case "$model" in
      transformer:absolute|transformer:delta|transformer:delta-bucket|mlp:absolute|lstm:absolute) ;;
      *) echo "unsupported model spec: $model" >&2; exit 2 ;;
    esac
  done
fi

for mode in smoke full; do
  for model in "${models[@]}"; do
    if [[ -f $output/$mode/${model/:/-}/comparison.json ]]; then
      echo "$mode $model already complete; skipping"
      continue
    fi
    while true; do
      echo "$(date -u +'%Y-%m-%d %H:%M:%S UTC') starting $mode $model" 
      if bash "$root/scripts/genai/wait_for_gpu.sh" \
          --gpu auto --max-wait-minutes 10080 --poll-seconds 120 \
          --dataset "$dataset" --output "$output" --mode "$mode" --model "$model"; then
        break
      else
        status=$?
        if (( status == 76 )); then
          echo "$mode $model waiting for another queue from this account" >&2
          sleep 120
          continue
        fi
        if (( status != 124 )); then
          echo "$mode $model stopped with exit $status" >&2
          exit "$status"
        fi
        echo "$mode $model reached its time cap; resuming its checkpoint" >&2
      fi
    done
  done
done
echo "model variants complete: ${models[*]}"
