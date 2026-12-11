#!/usr/bin/env python3
"""CLI for the project-local, room-independent YOLO multiview pipeline."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MPLCONFIGDIR", str(ROOT / ".cache/matplotlib"))
os.environ.setdefault("NUMBA_CACHE_DIR", str(ROOT / ".cache/numba"))
os.environ.setdefault("YOLO_CONFIG_DIR", str(ROOT / ".cache/ultralytics"))
os.environ.setdefault("TORCH_HOME", str(ROOT / ".cache/torch"))
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
os.environ.setdefault("OMP_NUM_THREADS", "2")

for key in ["MPLCONFIGDIR", "NUMBA_CACHE_DIR", "YOLO_CONFIG_DIR", "TORCH_HOME"]:
    Path(os.environ[key]).mkdir(parents=True, exist_ok=True)

from multi_camera.analysis.multiview_pose import main

if __name__ == "__main__":
    main()
