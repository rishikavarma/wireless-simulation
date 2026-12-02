#!/usr/bin/env bash
# Run on the Mac after TACC has finalized the windows and paired delta dataset.
# rsync is resumable; the local cache remains for later retries or verification.
set -euo pipefail

if (($# != 1)) || [[ $1 != /* ]]; then
  echo 'Usage: bash scripts/genai/stage_dataset.sh /absolute/TACC/path/to/windows-dataset' >&2
  exit 2
fi
SOURCE=${1%/}
NAME=${SOURCE##*/}
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
CACHE=${GENAI_STAGE_CACHE:-$ROOT/local/genai-stage}
TACC_HOST=${TACC_HOST:-tacc-vista}
GENAI_HOST=${GENAI_HOST:-rk32245@genai1.ece.utexas.edu}
GENAI_DATA=${GENAI_DATA:-/ssd1/rk32245/datasets}

for SUFFIX in '' '-delta-buckets'; do
  LOCAL=$CACHE/$NAME$SUFFIX
  REMOTE=$GENAI_DATA/$NAME$SUFFIX
  mkdir -p "$LOCAL"
  echo "TACC -> Mac: $SOURCE$SUFFIX"
  rsync -a --partial "$TACC_HOST:$SOURCE$SUFFIX/" "$LOCAL/"
  [[ -f $LOCAL/dataset-index.json && -f $LOCAL/post-complete.json ]] || {
    echo "transfer is incomplete: $LOCAL" >&2; exit 1;
  }
  ssh "$GENAI_HOST" "mkdir -p '$REMOTE'"
  echo "Mac -> GenAI: $REMOTE"
  rsync -a --partial "$LOCAL/" "$GENAI_HOST:$REMOTE/"
done

echo "ready on GenAI: $GENAI_DATA/$NAME"
