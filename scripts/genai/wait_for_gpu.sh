#!/usr/bin/env bash
# Best-effort idle-GPU watcher, intended to run inside tmux on one GenAI host.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash scripts/genai/wait_for_gpu.sh --gpu auto|ID [--max-wait-minutes N] [--poll-seconds N] TRAIN_ARGS...

TRAIN_ARGS are the usual --dataset, --output, --mode, and --model options for
train.sh. The watcher does not reserve GPUs or coordinate with other users.
EOF
}

GPU_CHOICE= WAIT_MINUTES=1440 POLL_SECONDS=120
TRAIN_ARGS=()
while (($#)); do
  case "$1" in
    --gpu|--max-wait-minutes|--poll-seconds)
      (($# >= 2)) || { usage >&2; exit 2; }
      case "$1" in
        --gpu) GPU_CHOICE=$2 ;;
        --max-wait-minutes) WAIT_MINUTES=$2 ;;
        --poll-seconds) POLL_SECONDS=$2 ;;
      esac
      shift 2 ;;
    --help|-h) usage; exit 0 ;;
    *) TRAIN_ARGS+=("$1"); shift ;;
  esac
done

[[ $GPU_CHOICE == auto || $GPU_CHOICE =~ ^[0-9]+$ ]] || { usage >&2; exit 2; }
[[ $WAIT_MINUTES =~ ^[0-9]+$ && $POLL_SECONDS =~ ^[0-9]+$ ]] || { usage >&2; exit 2; }
(( WAIT_MINUTES > 0 && POLL_SECONDS > 0 )) || { usage >&2; exit 2; }
command -v nvidia-smi >/dev/null || { echo 'nvidia-smi is required' >&2; exit 1; }
command -v flock >/dev/null || { echo 'flock is required' >&2; exit 1; }
nvidia-smi -L >/dev/null

TRAIN_SCRIPT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/train.sh
# Check dataset, statistics, Python, and model arguments before waiting.
bash "$TRAIN_SCRIPT" --gpu 0 --dry-run "${TRAIN_ARGS[@]}" >/dev/null

LOCK_DIR=${GENAI_LOCK_DIR:-/ssd1/rk32245/locks}
mkdir -p "$LOCK_DIR"
exec 9>"$LOCK_DIR/training.lock"
flock -n 9 || { echo 'another training watcher from this account holds the lock' >&2; exit 76; }

choose_gpu() {
  local index used util
  while IFS=, read -r index used util; do
    index=${index//[[:space:]]/}
    used=${used//[[:space:]]/}
    util=${util//[[:space:]]/}
    [[ $index =~ ^[0-9]+$ && $used =~ ^[0-9]+$ && $util =~ ^[0-9]+$ ]] || continue
    [[ $GPU_CHOICE == auto || $index == "$GPU_CHOICE" ]] || continue
    # A low-memory process can still belong to another user. Claim only a GPU
    # with no compute process, then let train.sh recheck utilization at launch.
    processes=$(nvidia-smi -i "$index" --query-compute-apps=pid \
      --format=csv,noheader,nounits | sed -n '/^[[:space:]]*[0-9]/p')
    if (( used <= 4096 && util <= 20 )) && [[ -z $processes ]]; then
      printf '%s\n' "$index"
      return 0
    fi
  done < <(nvidia-smi --query-gpu=index,memory.used,utilization.gpu --format=csv,noheader,nounits)
  return 1
}

DEADLINE=$(( $(date +%s) + WAIT_MINUTES * 60 ))
LAST=
echo "waiting up to $WAIT_MINUTES minutes for GPU $GPU_CHOICE; polling every $POLL_SECONDS seconds"
while (( $(date +%s) < DEADLINE )); do
  CANDIDATE=$(choose_gpu) || CANDIDATE=
  if [[ -n $CANDIDATE && $CANDIDATE == "$LAST" ]]; then
    echo "GPU $CANDIDATE was idle on two checks; starting training"
    if bash "$TRAIN_SCRIPT" --gpu "$CANDIDATE" "${TRAIN_ARGS[@]}"; then
      exit 0
    else
      STATUS=$?
      (( STATUS == 75 )) || exit "$STATUS"
      echo 'GPU became busy before launch; waiting again'
      LAST=
    fi
  else
    LAST=$CANDIDATE
  fi
  sleep "$POLL_SECONDS"
done
echo "no GPU stayed idle within $WAIT_MINUTES minutes" >&2
exit 1
