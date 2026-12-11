#!/usr/bin/env bash
# Install this project's isolated interpreter, packages, and official YOLO weights.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export UV_CACHE_DIR="$ROOT/.cache/uv"
export UV_PYTHON_INSTALL_DIR="$ROOT/.tools/python"
export UV_NATIVE_TLS=true
UV_BIN="${UV_BIN:-$(command -v uv || true)}"
if [[ -z "$UV_BIN" ]]; then
    echo 'Install uv or set UV_BIN to its executable.' >&2
    exit 1
fi
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    "$UV_BIN" venv --python 3.11 --managed-python "$ROOT/.venv"
fi
"$UV_BIN" pip install --python "$ROOT/.venv/bin/python" -r "$ROOT/requirements-pose.txt"
mkdir -p "$ROOT/models"
"$ROOT/.venv/bin/python" - "$ROOT/models/yolo11m-pose.pt" <<'PY'
from pathlib import Path
import sys
import urllib.request
target = Path(sys.argv[1])
if not target.exists():
    temporary = target.with_suffix('.download')
    urllib.request.urlretrieve(
        'https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11m-pose.pt',
        temporary,
    )
    temporary.replace(target)
print('YOLO weights:', target)
PY
"$ROOT/.venv/bin/python" "$ROOT/scripts/pilot.py" --help
