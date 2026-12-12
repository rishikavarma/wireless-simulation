#!/usr/bin/env bash
# Start a model queue after its independently staged datasets are verified.
set -euo pipefail

if (($# != 2)); then
  echo 'Usage: queue_when_ready.sh ABSOLUTE_DATASET OUTPUT_ROOT' >&2
  exit 2
fi
dataset=$1 output=$2
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)

echo "waiting for verified dataset: $dataset" 
while [[ ! -f $dataset/.transfer-ready ]]; do
  sleep 120
done
if [[ ${REQUIRE_DELTA_BUCKETS:-0} == 1 ]]; then
  echo "waiting for verified delta buckets: $dataset-delta-buckets"
  while [[ ! -f $dataset-delta-buckets/.transfer-ready ]]; do
    sleep 120
  done
fi
if [[ -n ${WAIT_FOR_PID:-} ]]; then
  echo "waiting for prior model queue PID $WAIT_FOR_PID"
  while kill -0 "$WAIT_FOR_PID" 2>/dev/null; do
    sleep 120
  done
fi

echo "datasets verified; starting models: ${MODEL_SPECS:-all}"
exec bash "$root/scripts/genai/queue_1505_models.sh" "$dataset" "$output"
