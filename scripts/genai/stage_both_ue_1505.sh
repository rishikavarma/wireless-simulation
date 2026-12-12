#!/usr/bin/env bash
# Stage the minRTT UE-only campaign first, then the fixed 10 ms UE-only campaign.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
vista=/scratch/12054/rishikavk/wireless-simulation
genai=/ssd1/rk32245/datasets
stage=${UE_STAGE_BASE:-/private/tmp/unum-ue-stage}

VISTA_SOURCE_CAMPAIGN=$vista/subset-1505-bent-pipe-ue-only \
GENAI_DATASET_CAMPAIGN=$genai/bent-pipe-1505-minrtt-ue-only \
UE_STAGE_ROOT=$stage/minrtt \
  bash "$root/scripts/genai/stage_ue_1505.sh"

VISTA_SOURCE_CAMPAIGN=$vista/subset-1505-bent-pipe-fixed10ms-ue-only \
GENAI_DATASET_CAMPAIGN=$genai/bent-pipe-1505-fixed10ms-ue-only \
UE_STAGE_ROOT=$stage/fixed10ms \
  bash "$root/scripts/genai/stage_ue_1505.sh"
