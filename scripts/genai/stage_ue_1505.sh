#!/usr/bin/env bash
# Resumable Vista -> local -> GenAI staging for a UE-only 1505-run dataset.
set -euo pipefail

: "${VISTA_SOURCE_CAMPAIGN:?set the finalized UE-only Vista campaign path}"
: "${GENAI_DATASET_CAMPAIGN:?set the GenAI dataset campaign path}"
: "${UE_STAGE_ROOT:?set a temporary local staging path}"
stage=$UE_STAGE_ROOT
vista=$VISTA_SOURCE_CAMPAIGN
remote=$GENAI_DATASET_CAMPAIGN
ssh_transport='ssh -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=10'
mkdir -p "$stage/absolute" "$stage/delta"

retry() {
  until "$@"; do
    echo "$(date -u +'%F %T UTC') transfer failed; retrying in 600 seconds" >&2
    sleep 600
  done
}

download() {
  local source=$1 dest=$2 expected=$3
  retry rsync -a --partial --stats -e "$ssh_transport" \
    "tacc-vista:$vista/$source/" "$stage/$dest/"
  # Interrupted rsync calls can leave hidden, incomplete NPZ temp files.
  find "$stage/$dest" -type f -name '.*.npz.*' -delete
  [[ -f $stage/$dest/post-complete.json && -f $stage/$dest/training-input-stats.json ]]
  [[ $(find "$stage/$dest" -type f | wc -l) -eq $expected ]]
  echo "$(date -u +'%F %T UTC') downloaded $dest"
}

upload() {
  local host=$1 source=$2 dest=$3 expected=$4
  local target="rk32245@$host.ece.utexas.edu"
  local local_hash remote_hash
  local_hash=$(shasum -a 256 "$stage/$source/dataset-index.json" \
    "$stage/$source/training-input-stats.json" \
    "$stage/$source/post-complete.json" | awk '{print $1}')
  while true; do
    retry rsync -a --partial --stats --exclude='.*.npz.*' -e "$ssh_transport" \
      "$stage/$source/" "$target:$remote/$dest/"
    if ! ssh -o BatchMode=yes "$target" \
      "find $remote/$dest -type f -name '.*.npz.*' -delete"; then
      echo "$(date -u +'%F %T UTC') could not clean stale rsync files on $host; retrying" >&2
      sleep 600
      continue
    fi
    remote_hash=$(ssh -o BatchMode=yes "$target" \
      "sha256sum $remote/$dest/dataset-index.json $remote/$dest/training-input-stats.json $remote/$dest/post-complete.json" \
      | awk '{print $1}') || remote_hash=
    if [[ $local_hash == "$remote_hash" ]] && ssh -o BatchMode=yes "$target" \
      "test \$(find $remote/$dest -type f ! -name .transfer-ready | wc -l) -eq $expected && touch $remote/$dest/.transfer-ready"; then
      break
    fi
    echo "$(date -u +'%F %T UTC') verification failed for $host $dest; retrying" >&2
    sleep 600
  done
  echo "$(date -u +'%F %T UTC') verified $host $dest"
}

download windows-random-c10-p10-step1-10 absolute 52 & absolute_pid=$!
download windows-random-c10-p10-step1-10-delta-buckets delta 52 & delta_pid=$!
wait "$absolute_pid"

upload genai1 absolute absolute 52 & genai1_pid=$!
upload genai3 absolute absolute 52 & genai3_pid=$!
upload genai4 absolute absolute 52 & genai4_pid=$!
wait "$delta_pid"
upload genai3 delta absolute-delta-buckets 52 & delta_upload_pid=$!
wait "$genai1_pid"
wait "$genai3_pid"
wait "$genai4_pid"
wait "$delta_upload_pid"
echo "$(date -u +'%F %T UTC') all UE-only datasets staged: $vista"
