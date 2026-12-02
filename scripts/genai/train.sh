#!/usr/bin/env bash
# Run one UNUM comparison at a time on one explicitly selected GenAI-ECE GPU.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash scripts/genai/train.sh --dataset DIR --output DIR --gpu ID [--mode smoke|full] [--model NAME] [--bucket-features FILE] [--max-hours N] [--dry-run]

The dataset must be finalized on TACC and copied here first. One model runs
per full job, with an 11-hour cap and epoch-checkpoint resume. The default is
transformer:delta. Delta-bucket models require the paired DIR-delta-buckets
dataset, also prepared on TACC.
EOF
}

DATASET= OUTPUT= GPU_ID= MODE=full MODEL=transformer:delta MAX_HOURS= DRY_RUN=0 BUCKET_FEATURES=
while (($#)); do
  case "$1" in
    --dataset|--output|--gpu|--mode|--model|--max-hours|--bucket-features)
      (($# >= 2)) || { usage >&2; exit 2; }
      case "$1" in
        --dataset) DATASET=$2 ;;
        --output) OUTPUT=$2 ;;
        --gpu) GPU_ID=$2 ;;
        --mode) MODE=$2 ;;
        --model) MODEL=$2 ;;
        --max-hours) MAX_HOURS=$2 ;;
        --bucket-features) BUCKET_FEATURES=$2 ;;
      esac
      shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

[[ -n $DATASET && -n $OUTPUT && $GPU_ID =~ ^[0-9]+$ ]] || { usage >&2; exit 2; }
[[ $MODE == smoke || $MODE == full ]] || { echo 'mode must be smoke or full' >&2; exit 2; }
if [[ -z $MAX_HOURS ]]; then
  if [[ $MODE == smoke ]]; then MAX_HOURS=1; else MAX_HOURS=11; fi
fi
[[ $MAX_HOURS =~ ^[0-9]+$ ]] && (( MAX_HOURS > 0 && MAX_HOURS < 12 )) || {
  echo 'max-hours must be an integer from 1 to 11' >&2; exit 2;
}
[[ -f $DATASET/dataset-index.json && -f $DATASET/post-complete.json ]] || {
  echo "not a finalized windows dataset: $DATASET" >&2; exit 1;
}
case "$MODEL" in
  all|transformer:delta|transformer:absolute|mlp:absolute|lstm:absolute|transformer:delta-bucket|mlp:delta-bucket|lstm:delta-bucket) ;;
  *) echo "unknown model: $MODEL" >&2; exit 2 ;;
esac
[[ $MODE != full || $MODEL != all ]] || {
  echo 'full mode runs one model per job; select a specific --model' >&2; exit 2;
}
if [[ $MODEL == all || $MODEL == *:delta-bucket ]]; then
  [[ -f $DATASET-delta-buckets/dataset-index.json && -f $DATASET-delta-buckets/post-complete.json ]] || {
    echo "paired delta-bucket dataset is missing: $DATASET-delta-buckets" >&2; exit 1;
  }
fi

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PY=${GENAI_PYTHON:-${GENAI_VENV:-/ssd1/rk32245/venv}/bin/python}
[[ -x $PY ]] || { echo "Python environment missing: $PY; run scripts/genai/setup.sh" >&2; exit 1; }

if [[ $MODE == smoke ]]; then
  BUDGET=(--trials compact --epochs 1 --patience 1 --batch-size 128
          --train-windows-per-epoch 2000 --validation-windows 500 --test-windows 2000)
else
  BUDGET=(--trials w256 --epochs 60 --patience 60 --batch-size 256
          --train-windows-per-epoch 250000 --validation-windows 20000 --test-windows 200000)
fi

require_idle_gpu() {
  STATUS=$(nvidia-smi -i "$GPU_ID" --query-gpu=memory.used,utilization.gpu --format=csv,noheader,nounits)
  IFS=, read -r USED UTIL <<<"$STATUS"
  USED=${USED//[[:space:]]/}; UTIL=${UTIL//[[:space:]]/}
  if (( USED > 4096 || UTIL > 20 )); then
    echo "GPU $GPU_ID is in use ($USED MiB, $UTIL%); choose an idle GPU" >&2
    exit 75
  fi
}

if (( ! DRY_RUN )); then
  command -v nvidia-smi >/dev/null || { echo 'nvidia-smi is required' >&2; exit 1; }
  command -v timeout >/dev/null || { echo 'timeout is required to cap job duration' >&2; exit 1; }
  require_idle_gpu
  CUDA_VISIBLE_DEVICES="$GPU_ID" "$PY" -c 'import torch; assert torch.cuda.is_available(), "CUDA unavailable"; print(torch.cuda.get_device_name(0))'
fi

for SPEC in transformer:delta transformer:absolute mlp:absolute lstm:absolute \
            transformer:delta-bucket mlp:delta-bucket lstm:delta-bucket; do
  [[ $MODEL == all || $MODEL == "$SPEC" ]] || continue
  ARCH=${SPEC%%:*}; TARGET=${SPEC#*:}
  INPUT=$DATASET
  [[ $TARGET != delta-bucket ]] || INPUT=$DATASET-delta-buckets
  STATS=$INPUT/training-input-stats.json
  if [[ -n $BUCKET_FEATURES && ! -f $BUCKET_FEATURES ]]; then
    echo "bucket feature selection is missing: $BUCKET_FEATURES" >&2
    exit 1
  fi
  if [[ $MODE == full && ! -f $STATS ]]; then
    echo "TACC-precomputed input statistics are missing: $STATS" >&2
    exit 1
  fi
  DEST=$OUTPUT/$MODE/$ARCH-$TARGET
  if [[ -f $DEST/comparison.json ]]; then
    echo "already complete: $DEST"
    continue
  fi
  CMD=("$PY" "$REPO/scripts/models/train_unum_buckets.py"
       --dataset "$INPUT" --output "$DEST" --architecture "$ARCH"
       --target "$TARGET" "${BUDGET[@]}" --device cuda)
  [[ ! -f $STATS ]] || CMD+=(--input-stats "$STATS")
  [[ -z $BUCKET_FEATURES ]] || CMD+=(--bucket-features "$BUCKET_FEATURES")
  [[ ! -f $DEST/w256-latest.pt && ! -f $DEST/compact-latest.pt ]] || CMD+=(--resume)
  if (( DRY_RUN )); then
    printf '%q ' timeout --signal=TERM --kill-after=60s "${MAX_HOURS}h" env CUDA_VISIBLE_DEVICES="$GPU_ID" OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4 MKL_NUM_THREADS=4 "${CMD[@]}"
    printf '\n'
    continue
  fi
  mkdir -p "$(dirname "$DEST")"
  require_idle_gpu
  echo "training $SPEC on GPU $GPU_ID; log: $DEST.log"
  if timeout --signal=TERM --kill-after=60s "${MAX_HOURS}h" \
      env CUDA_VISIBLE_DEVICES="$GPU_ID" OMP_NUM_THREADS=4 \
      OPENBLAS_NUM_THREADS=4 MKL_NUM_THREADS=4 "${CMD[@]}" >"$DEST.log" 2>&1; then
    :
  else
    STATUS=$?
    if (( STATUS == 124 )); then
      echo "training reached the ${MAX_HOURS}h limit; rerun to resume from its last completed epoch" >&2
    fi
    exit "$STATUS"
  fi
  [[ -f $DEST/comparison.json ]] || { echo "training did not produce $DEST/comparison.json" >&2; exit 1; }
done
