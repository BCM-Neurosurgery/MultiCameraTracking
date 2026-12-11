#!/usr/bin/env bash
set -euo pipefail
ROOT="${MULTIVIEW_POSE_ROOT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
PYTHON="${POSE_PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
    echo 'Project environment is missing. Run scripts/setup_pose.sh first.' >&2
    exit 1
fi
export CUDA_CACHE_PATH="$ROOT/.cache/cuda"
mkdir -p "$CUDA_CACHE_PATH"
exec "$PYTHON" "$ROOT/scripts/pilot.py" run "$@"
