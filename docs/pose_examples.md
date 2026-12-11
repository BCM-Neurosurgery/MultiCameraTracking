# Room-independent calibration and YOLO pose examples

Supply a calibration-video directory, recording prefix, output directory, and
optional time interval. Replace `DATE` and `TIME` in example paths with your
recording date and time. The same implementation works for any room.
`--environment` is an optional label recorded in metadata; it does not select
room-specific processing.

The estimator is **Ultralytics YOLO11m Pose**, with 17 COCO body keypoints.
Its interpreter, packages and weights are installed inside this repository.
There are no dependencies on Python environments, models or code in other
scratch repositories. Calibration reuses this repository's
`multi_camera.analysis.calibration.calibrate_bundle` function.

## Setup

Requires Bash, uv and network access for the initial downloads:

```bash
cd /mnt/labworlds/Provenza/timon/BCM_MultiCameraTracking/MultiCameraTracking
bash scripts/setup_pose.sh
```

This creates `.venv/`, `.tools/python/`, `.cache/` and
`models/yolo11m-pose.pt`. Packages are specified in
[requirements-pose.txt](../requirements-pose.txt); weights come from the official
Ultralytics assets release. Generated files are ignored by Git. `UV_BIN` can
select an installed uv executable. Launchers default to `.venv/bin/python`;
`POSE_PYTHON` explicitly overrides that interpreter if needed.

## Calibration and full-video pose in one command

Run on an allocated compute node. Use `--device 0` for CUDA, `--device cpu` for
CPU, or `--device auto` to choose based on hardware availability.

```bash
bash scripts/run_pose.sh \
  --environment sleep \
  --calibration-dir /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/calibration \
  --recording /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/TRBD001_DATE_TIME \
  --output outputs/yolo/sleep_TIME \
  --device 0
```

`--recording` is the **prefix without `.mp4` or a camera serial**. It identifies
`PREFIX.json` and the `PREFIX.SERIAL.mp4` files. Workstation paths starting with
`/Volumes/datalake` map to `/mnt/datalake` on the cluster.

The entire recording is processed unless a time interval is supplied. To select
seconds 60–72, append `--start 60 --end 72` or `--start 60 --duration 12` to the
run command.

Start/end are encoded-video playback seconds, with end exclusive. Frame
selection uses the measured video FPS. `--stride 3` samples every third source
frame, approximately 10 fps for these recordings. Acquisition timestamps and
source frame indices are retained separately.

## Submit either example to Slurm

Run submissions from the repository root; relative paths are interpreted there.
GPU jobs use **guppy**. Scheduler arguments go before `--`; pipeline arguments
go after it. The launcher preserves quoting and exports the project root so
Slurm's copied batch script can find the local environment.

Lounge, full recording:

```bash
bash scripts/submit_pose.sh --job-name yolo-lounge --time 02:00:00 -- \
  --environment lounge \
  --calibration-dir /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/lounge/calibration \
  --recording /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/lounge/TRBD001_DATE_TIME \
  --output outputs/yolo/lounge_TIME \
  --device 0
```

Sleep, full recording:

```bash
bash scripts/submit_pose.sh --job-name yolo-sleep --time 02:00:00 -- \
  --environment sleep \
  --calibration-dir /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/calibration \
  --recording /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/TRBD001_DATE_TIME \
  --output outputs/yolo/sleep_TIME \
  --device 0
```

Append `--start` and `--end` after `--` to select a shorter timeframe. Scheduler
options include `--cpus`, `--memory`, `--time`, `--job-name`,
`--dependency afterok:JOBID`, and `--dry-run`. Defaults request guppy, one L40 MPS
allocation, 12 CPU cores, 32 GB RAM and two hours. Logs are in `outputs/slurm/`.
`--dry-run` prints the command without submitting it.

For CPU processing, put `--cpu` before `--`; this selects Universal and passes
`--device cpu`. GPU requests for other partitions are rejected. Calibration and
triangulation run on CPU; YOLO inference runs on the selected device. GPU video
encoding is optional and separate from GPU pose inference.

## Calibration separately and reuse

```bash
bash scripts/run_calibration.sh \
  --calibration-dir /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/calibration \
  --output outputs/calibrations/sleep_DATE

bash scripts/run_pose.sh \
  --calibration-file outputs/calibrations/sleep_DATE/calibration.json \
  --recording /mnt/datalake/TRBD-53761/TRBD001/NBU/DATE/video/sleep/TRBD001_DATE_TIME \
  --start 300 --duration 12 \
  --output outputs/yolo/sleep_preview \
  --device 0
```

To submit just calibration on a CPU node:

```bash
bash scripts/submit_pose.sh --cpu --stage calibration --job-name camera-calibration -- \
  --calibration-dir /path/to/environment/calibration \
  --output outputs/calibrations/my_environment
```

`--calibration-dir` and `--calibration-file` are mutually exclusive. If both are
omitted, an existing `OUTPUT/calibration.json` is used. Its camera serials and
resolutions must match, and the cameras must not have moved. Recording cameras
without calibration are displayed and labeled but do not contribute to 3D.

Calibration videos must follow `BASE.SERIAL.mp4`. Use `--calibration-base BASE`
when the directory contains multiple sessions. The default board is 7 columns
by 5 rows, DICT_6X6_250, with marker/square ratio 0.8. Configure dimensions and
sampling with `--board-cols`, `--board-rows`, `--marker-ratio`, and
`--calibration-step`. Omit `--square-mm` for board-square units; supply a measured
square size to obtain millimeters. No physical size is guessed from the room.

## Explanation of pilot.py

[scripts/pilot.py](../scripts/pilot.py) is the CLI entry point. Processing lives
in [multiview_pose.py](../multi_camera/analysis/multiview_pose.py).

| Stage | Processing | Main files |
|---|---|---|
| `detect` | Detect ChArUco corners in the selected calibration videos; cache against source and board settings. | `board_SERIAL.npz`, `board_manifest.json` |
| `calibrate` | Fit camera matrices, distortion and extrinsics with bundle adjustment. | `calibration.json` |
| `calibration` | Run both preceding stages. | Same as above |
| `poses` | Validate frame IDs, synchronization and interval; estimate batched YOLO poses for calibrated views. | Camera checkpoints, `poses2d.npz`, `run_input.json` |
| `reconstruct` | Undistort detections, confidence-weighted DLT, robust multi-view rejection and refitting. | `pose3d.npz`, `quality.json` |
| `render` | Camera grid with 2D and reprojected-3D overlays beside a fixed 3D view. | Combined MP4, or numbered render parts |
| `run` | All stages, bounded rendering, joining, frame-count checks and complete decode validation. | `pose_all_views_3d.mp4`, `run_state.json`, `final_video.json` |

Stages can also be called directly:

```bash
.venv/bin/python scripts/pilot.py --help
.venv/bin/python scripts/pilot.py reconstruct --output outputs/yolo/sleep_preview
.venv/bin/python scripts/pilot.py render --output outputs/yolo/sleep_preview
```

The keypoint order is COCO-17: nose; left/right eyes and ears; shoulders,
elbows, wrists, hips, knees and ankles. `poses2d.npz` contains camera × frame ×
17 × 3 arrays of pixel X, pixel Y and confidence. `pose3d.npz` contains frame ×
17 × XYZ coordinates, supporting-camera masks, residuals, source indices, FPS,
units and joint names. Rejected coordinates are NaN.

Default 3D checks require keypoint confidence at least 0.5, two supporting views,
ray angle at least 3 degrees, positive depth and less than 20 pixels of
reprojection error per supporting view. The refitted point is checked again.
Configure these with `--keypoint-conf`, `--min-views`, `--min-ray-angle` and
`--max-reprojection-error`. No temporal smoothing, gap filling or manual joint
correction is applied.

## Person selection and checkpoints

The default `--person-policy single` stops on multiple detected people rather
than silently choosing an identity. Supply camera ROIs with `--rois FILE`:

```json
{
  "24253450": [0.2, 0.1, 0.95, 1.0],
  "24253448": null
}
```

Rectangles are normalized `[x0,y0,x1,y1]`; null excludes a camera from detection.
`--person-policy highest-confidence` explicitly selects the most confident
person independently in each frame; it does not ensure cross-camera identity.

`--model`, `--device`, `--imgsz`, `--batch-size` and `--detection-conf` control
inference. Defaults are the project-local YOLO11m weights, image size 960 and
batch size 8. Alternative checkpoints must use the COCO-17 joint layout.

Per-camera checkpoints include fingerprints for the source, metadata,
calibration, model weights, ROI, selected frames and inference settings. Matching
checkpoints resume; writes replace the last good checkpoint atomically.
Incompatible caches are rejected. Use a new output directory
when changing those inputs or switching from MediaPipe to YOLO. `poses --camera
SERIAL` processes one checkpoint; a subsequent `poses` call without that flag
assembles all calibrated views.

## Rendering and spatial reference

Two camera columns are used by default; `--columns` changes this. Rows follow
the camera count. **Green** lines are reconstructed 3D joints projected into
that camera. **Light blue** lines are independent YOLO 2D estimates.
`--chunk-frames` and `--render-workers` control end-to-end rendering.
`render --render-start N --render-count M` addresses output-sample indices, not
seconds. Every chunk uses bounds computed from the complete saved 3D sequence.

Video encoding defaults to CPU `libx264`, using FFmpeg on PATH or the project's
bundled binary. On guppy, optional GPU encoding uses `--video-encoder h264_nvenc
--ffmpeg /path/to/compatible/ffmpeg`. No room-specific encoder build is needed.

There are **no hard-coded room landmarks** and no automatic floor-plane claim.
The default display uses camera coordinates. To supply an independently measured
upright frame, explicitly pass `--display-frame reference.json`:

```json
{
  "rotation_camera0_to_display": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
  "origin_camera0": [0, 0, 0],
  "units": "board_square",
  "axis_labels": ["X", "Y", "Z"],
  "reference_text": "User-supplied coordinate frame"
}
```

This identity example does not establish gravity or a floor. The rotation must
be orthonormal/right handed; origin and calibration units must agree. An optional
`calibration_signature` binds the transform to the calibration. Coordinates and
bounds remain fixed across frames, preserving standing/sitting translation.
`pose3d_display.npz` stores the displayed coordinates.

Confidence and reprojection checks measure consistency, not ground-truth
accuracy. Occluded body parts may remain missing or be estimated incorrectly.
Encoded playback times differ slightly from acquisition times; use the saved
source indices and acquisition timestamps when aligning with other sensors.

## Previous examples

The original full-length [lounge video](../outputs/lounge_DATE/TIME_full/pose_all_views_3d.mp4)
and [sleep video](../outputs/sleep_DATE/TIME/pose_all_views_3d.mp4) used
MediaPipe. They remain historical artifacts and are not relabeled as YOLO runs.
Use the parameterized commands above with new output folders for YOLO results.
The historical run reports and [SAM assessment](sam3d_lounge_assessment.md)
are retained; the room-specific launch scripts have been replaced.

## Validation of the rewrite

Focused tests cover measured-FPS interval selection, triangulation and outlier
rejection, depth/parallax checks, explicit reference transforms, person selection,
ChArUco corner recovery, argument forwarding and Slurm-spool root handling.
Fresh sleep calibration completed in the isolated environment with a fitting
residual of 0.164 px. Two-second end-to-end YOLO CUDA runs passed for both
[sleep](../outputs/yolo_checks/sleep/pose_all_views_3d.mp4) and
[lounge](../outputs/yolo_checks/lounge_confidence/pose_all_views_3d.mp4).
The lounge check explicitly used `--person-policy highest-confidence`; the
strict default had correctly stopped on multiple detections. These are short
validation clips, not regenerated full-length YOLO recordings.
