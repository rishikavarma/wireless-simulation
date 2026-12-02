#!/usr/bin/env bash
# Satellite (sat-bs-handset) dataset generation and training-data preparation on TACC (Vista,
# Lonestar6 or Stampede3). Run on a TACC login node from the repository copy in $WORK
# (scripts/tacc/sync.sh puts it there).
#
#   bash scripts/tacc/satellite_study.sh info      # system, allocation, queues, state; changes nothing
#   bash scripts/tacc/satellite_study.sh setup     # login node: venv, ns-3.48 + 5G-LENA v5.1 sources
#   bash scripts/tacc/satellite_study.sh build     # sbatch: patch, build, smoke run + tokenization
#   bash scripts/tacc/satellite_study.sh pilot     # sbatch: 150-run streamed dataset (end-to-end check)
#   bash scripts/tacc/satellite_study.sh dataset   # sbatch: a campaign; DATASET_ARGS selects it
#   bash scripts/tacc/satellite_study.sh prepare-train # sbatch: make paired delta buckets on CPU
#   bash scripts/tacc/satellite_study.sh status
#   bash scripts/tacc/satellite_study.sh write     # write the batch scripts only
#
# Environment: ACCOUNT (Slurm -A), DATASET (a finalized windows directory; default: the
# pilot's default dataset), DATASET_ARGS (run_dataset.py arguments for
# `dataset`, e.g. "--preset full --stream --design-file scripts/dataset/short_dataset.json"),
# DATASET_NODES/HOURS, AFTER (job id the submitted job waits for). Data live in $SCRATCH/wireless-simulation (purged after 10 idle days).
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SYSTEM=${TACC_SYSTEM:-unknown}
BASE=${SAT_SCRATCH:-$SCRATCH/wireless-simulation}
VENV=${VENV:-$BASE/venv}
PY="$VENV/bin/python"
SLURM_DIR="$BASE/slurm"

case "$SYSTEM" in
  vista)     CPU_Q=gg;     DEV_Q=gh-dev;      CORES=144; DEV_CORES=72 ;;
  ls6)       CPU_Q=normal; DEV_Q=development; CORES=128; DEV_CORES=128 ;;
  stampede3) CPU_Q=icx;    DEV_Q=skx-dev;     CORES=80;  DEV_CORES=48 ;;
  *) echo "unsupported TACC_SYSTEM '$SYSTEM'" >&2; exit 2 ;;
esac
# 5G-LENA runs need a few GB each; keep ~3.5 GB of node memory per concurrent simulation.
SIM_JOBS=${SIM_JOBS:-$([[ $SYSTEM == vista ]] && echo 64 || echo $(( CORES / 2 )))}

modules() {
  case "$SYSTEM" in
    vista) cat <<'EOF'
module load gcc/14.2.0 2>/dev/null || module load gcc
module load cmake/3.31.5 2>/dev/null || true
module load eigen/3.4.0 2>/dev/null || true
EOF
    ;;
    # Lonestar6 defaults to Intel; its python3 module needs Intel's runtime, so with GCC
    # use the standalone python/3.12.11 module (the venv is built from it).
    ls6) cat <<'EOF'
module load gcc/13.2.0 2>/dev/null || module load gcc
module load cmake/3.31.5 2>/dev/null || true
module load eigen/3.4.0 2>/dev/null || true
module load python/3.12.11
EOF
    ;;
    *) cat <<'EOF'
module load gcc 2>/dev/null || true
module load cmake 2>/dev/null || true
module load eigen 2>/dev/null || true
module load python3 2>/dev/null || true
EOF
    ;;
  esac
}

write_job() {  # NAME QUEUE NODES HOURS BODY
  local name=$1 queue=$2 nodes=$3 hours=$4 body=$5 per_node=$CORES path="$SLURM_DIR/$1.sbatch"
  [[ $queue == "$DEV_Q" ]] && per_node=$DEV_CORES
  mkdir -p "$SLURM_DIR"
  cat > "$path" <<EOF
#!/bin/bash
#SBATCH -J sat-$name
#SBATCH -o $SLURM_DIR/$name.o%j
#SBATCH -e $SLURM_DIR/$name.o%j
#SBATCH -p $queue
#SBATCH -N $nodes
#SBATCH -n $((nodes * per_node))
#SBATCH -t $hours:00:00
$([[ -n "${ACCOUNT:-}" ]] && echo "#SBATCH -A $ACCOUNT")
set -euo pipefail
$(modules)
# Eigen from the module, for ns-3/5G-LENA's find_package(Eigen3).
[[ -n "\${TACC_EIGEN_DIR:-}" ]] && export CMAKE_PREFIX_PATH="\$TACC_EIGEN_DIR\${CMAKE_PREFIX_PATH:+:\$CMAKE_PREFIX_PATH}"
source "$VENV/bin/activate"
export PYTHONUNBUFFERED=1 MPLCONFIGDIR=/tmp/mpl-\$USER SETUP_KEEP_SHELL_RC=1
cd "$REPO"
$body
EOF
  echo "$path"
}

info() {
  echo "system $SYSTEM; cpu=$CPU_Q ($CORES cores) dev=$DEV_Q; repo $REPO; data $BASE"
  /usr/local/etc/taccinfo 2>/dev/null || true
  [[ -x "$PY" ]] && "$PY" -c "import numpy, torch; print('numpy', numpy.__version__, 'torch', torch.__version__)" || echo "venv not set up yet"
  ls "$REPO"/ns-3-dev/build/scratch/sat-bs-handset/*sat-bs-handset* 2>/dev/null | head -1 || echo "sat-bs-handset not built yet"
}

setup() {
  eval "$(modules)"
  mkdir -p "$BASE"
  [[ -x "$PY" ]] || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  if [[ $SYSTEM == vista ]]; then
    "$VENV/bin/pip" install -q torch --index-url https://download.pytorch.org/whl/cu129
  else
    # Lonestar6/Stampede3 drivers support CUDA <= 12.8, so not PyPI's default CUDA 13 build.
    "$VENV/bin/pip" install -q 'torch>=2.2,<3' --index-url https://download.pytorch.org/whl/cu126
  fi
  "$VENV/bin/pip" install -q numpy matplotlib
  # Compute nodes may have no outbound network: fetch sources here, build in a batch job.
  [[ -d "$REPO/ns-3-dev/.git" ]] || git clone -q --depth 1 --branch ns-3.48 https://gitlab.com/nsnam/ns-3-dev.git "$REPO/ns-3-dev"
  mkdir -p "$REPO/ns-3-dev/contrib"
  [[ -d "$REPO/ns-3-dev/contrib/nr/.git" ]] || git clone -q --depth 1 --branch v5.1 https://gitlab.com/cttc-lena/nr.git "$REPO/ns-3-dev/contrib/nr"
  "$PY" -c "import numpy, torch; print('venv ok: torch', torch.__version__)"
}

build_job() {
  # setup.sh: --simulator-only skips pip and its smoke step (both assume a non-venv
  # Python); the smoke run and tokenization are repeated here inside the venv.
  write_job build "$CPU_Q" 1 03 "bash scripts/setup.sh --skip-deps --simulator-only
cd ns-3-dev
./ns3 run 'sat-bs-handset --config=scratch/sat-bs-handset/config/smoke.json'
cd '$REPO'
prefix=\$(python -c 'import json; print(json.load(open(\"scratch/sat-bs-handset/config/smoke.json\"))[\"output\"][\"prefix\"])')
python scripts/dataset/bucketize_metrics.py --config scratch/sat-bs-handset/config/smoke.json \\
  --tcp results/\$prefix/\$prefix-tcp.csv --sinr-dl results/\$prefix/\$prefix-sinr-dl.csv \\
  --sinr-ul results/\$prefix/\$prefix-sinr-ul.csv --num-buckets 50
echo 'smoke run and tokenization passed'"
}

dataset_job() {  # NAME NODES HOURS ARGS
  write_job "$1" "$CPU_Q" "$2" "$3" "python scripts/dataset/run_dataset.py $4 --jobs $SIM_JOBS"
}

pilot_job() {
  dataset_job pilot 1 06 "--preset full --stream --profile-count 50 --replicates 3 --observation-seconds 20 \
--out-dir '$BASE/pilot' --run-prefix tacc-pilot --batch-runs $SIM_JOBS --calibration-runs 12"
}

prepare_train_job() {
  local dataset=${DATASET:-$BASE/pilot/windows-random-c10-p10-step1-10}
  write_job prepare-train "$CPU_Q" 1 24 "[[ -f '$dataset/post-complete.json' ]] || { echo 'not a finalized windows dataset: $dataset'; exit 1; }
if [[ ! -f '$dataset-delta-buckets/post-complete.json' ]]; then
  python scripts/dataset/make_delta_bucket_dataset.py --source '$dataset' --output '$dataset-delta-buckets'
fi
python scripts/models/precompute_input_stats.py --dataset '$dataset'
python scripts/models/precompute_input_stats.py --dataset '$dataset-delta-buckets'
echo 'ready for GenAI transfer: $dataset and $dataset-delta-buckets'"
}

status() {
  squeue -u "$USER" -o '%.10i %.14j %.8P %.8T %.10M %.5D %R' || true
  [[ -f "$BASE/pilot/default-dataset.json" ]] && cat "$BASE/pilot/default-dataset.json" || true
}

# AFTER=<job id> makes a submitted job wait for that job. TACC's sbatch wrapper also prints
# "--> Verifying ..." lines on stdout, so keep only the job id.
submit() { sbatch --parsable ${AFTER:+--dependency=afterok:$AFTER} "$1" | grep -Eo '^[0-9]+' | tail -n 1; }

case "${1:-}" in
  info) info ;;
  setup) setup ;;
  build) submit "$(build_job)" ;;
  pilot) submit "$(pilot_job)" ;;
  dataset) [[ -n "${DATASET_ARGS:-}" ]] || { echo "set DATASET_ARGS" >&2; exit 2; }
           submit "$(dataset_job dataset "${DATASET_NODES:-1}" "${DATASET_HOURS:-48}" "$DATASET_ARGS")" ;;
  prepare-train) submit "$(prepare_train_job)" ;;
  status) status ;;
  write) build_job; pilot_job; prepare_train_job ;;
  *) sed -n '2,22p' "$0"; exit 2 ;;
esac
