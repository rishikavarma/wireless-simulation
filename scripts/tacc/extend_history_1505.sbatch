#!/bin/bash
# Submit on Lonestar6 after staging the saved 1,505-run 10+10 windows:
# sbatch --export=ALL,TOKEN_MODE=minrtt scripts/tacc/extend_history_1505.sbatch
# sbatch --export=ALL,TOKEN_MODE=fixed10ms scripts/tacc/extend_history_1505.sbatch
#SBATCH -J unum-history
#SBATCH -p normal
#SBATCH -A CCR26050
#SBATCH -N 1
#SBATCH -n 1
#SBATCH -c 16
#SBATCH -t 24:00:00
#SBATCH -o /scratch/12054/rishikavk/wireless-simulation/history-study/history-%x-%j.log

set -euo pipefail
case ${TOKEN_MODE:-} in
  minrtt|fixed10ms) ;;
  *) echo 'set TOKEN_MODE=minrtt or fixed10ms' >&2; exit 2 ;;
esac
BASE=$SCRATCH/wireless-simulation/history-study
REPO=$WORK/wireless-simulation
PY=$SCRATCH/wireless-simulation/venv/bin/python
FEATURES=$REPO/local/unum-full-20261109/nonconstant-features.json
cd "$REPO"
export PYTHONUNBUFFERED=1 OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4 MKL_NUM_THREADS=4
"$PY" scripts/dataset/extend_history_windows.py \
  --source "$BASE/source-$TOKEN_MODE" --output "$BASE/$TOKEN_MODE" \
  --contexts 20 50
for CONTEXT in 20 50; do
  "$PY" scripts/models/precompute_input_stats.py \
    --dataset "$BASE/$TOKEN_MODE/windows-c$CONTEXT-p10" \
    --bucket-features "$FEATURES"
done
