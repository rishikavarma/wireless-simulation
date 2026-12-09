#!/bin/bash
#SBATCH -J ue-only
#SBATCH -p gg
#SBATCH -N 1
#SBATCH -n 144
#SBATCH -t 12:00:00
set -euo pipefail

: "${SOURCE_CAMPAIGN:?set SOURCE_CAMPAIGN to a finalized token campaign}"
: "${OUTPUT_CAMPAIGN:?set OUTPUT_CAMPAIGN to a new UE-only campaign path}"
REPO=${REPO:-${SLURM_SUBMIT_DIR:?submit from the corresponding campaign source checkout}}
[[ -f "$REPO/scripts/dataset/project_ue_dataset.py" ]] || {
  echo "UE dataset projector missing from $REPO" >&2
  exit 1
}
VENV=${VENV:-$SCRATCH/wireless-simulation/venv}
source "$VENV/bin/activate"
export PYTHONUNBUFFERED=1 OMP_NUM_THREADS=4 MKL_NUM_THREADS=4
cd "$REPO"

python scripts/dataset/project_ue_dataset.py \
  --source "$SOURCE_CAMPAIGN" --output "$OUTPUT_CAMPAIGN"
windows=$OUTPUT_CAMPAIGN/windows-random-c10-p10-step1-10
if [[ ! -f "$windows-delta-buckets/post-complete.json" ]]; then
  python scripts/dataset/make_delta_bucket_dataset.py \
    --source "$windows" --output "$windows-delta-buckets"
fi
python scripts/models/precompute_input_stats.py --dataset "$windows"
python scripts/models/precompute_input_stats.py --dataset "$windows-delta-buckets"
echo "UE-only absolute and delta datasets ready: $windows"
