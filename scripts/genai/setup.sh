#!/usr/bin/env bash
# Run on a GenAI-ECE host. Install only the packages needed by the GPU trainer.
set -euo pipefail

VENV=${GENAI_VENV:-/ssd1/rk32245/venv}
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install 'torch>=2.2,<3' --index-url https://download.pytorch.org/whl/cu128
"$VENV/bin/python" -m pip install 'numpy>=1.24' 'matplotlib>=3.5'
"$VENV/bin/python" -c 'import torch, numpy, matplotlib; print("torch", torch.__version__, "CUDA build", torch.version.cuda, "CUDA available", torch.cuda.is_available())'
