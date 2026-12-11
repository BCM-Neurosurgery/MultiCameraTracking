"""Room-independent ChArUco calibration and YOLO/COCO-17 multiview reconstruction."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
JOINT_NAMES = [
    "nose",
    "left_eye",
    "right_eye",
    "left_ear",
    "right_ear",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
]
EDGES = [(0, 1), (0, 2), (1, 3), (2, 4), (5, 6), (5, 7), (7, 9), (6, 8), (8, 10), (5, 11), (6, 12), (11, 12), (11, 13), (13, 15), (12, 14), (14, 16)]


def read_json(path):
    return json.loads(Path(path).read_text())


def dump(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False))
    temporary.replace(path)


def save_npz(path, **values):
    """Replace checkpoints atomically so preemption leaves the last good file intact."""
    path = Path(path)
    temporary = path.with_name(f".{path.stem}.{os.getpid()}.tmp.npz")
    try:
        np.savez_compressed(temporary, **values)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def file_info(path):
    path = Path(path).resolve()
    stat = path.stat()
    return dict(path=str(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns)


def file_hash(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def open_video(path):
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    if not cap.isOpened():
        raise ValueError(f"Cannot open video: {path}")
    return cap


def sequential_frame(cap, frame):
    position = int(cap.get(cv2.CAP_PROP_POS_FRAMES))
    if position > frame or (position == 0 and frame > 30):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame))
        position = int(cap.get(cv2.CAP_PROP_POS_FRAMES))
    while position < frame:
        if not cap.grab():
            return False, None
        position += 1
    return cap.read()


def video_info(path):
    cap = open_video(path)
    try:
        return dict(
            frames=int(cap.get(cv2.CAP_PROP_FRAME_COUNT)),
            fps=cap.get(cv2.CAP_PROP_FPS),
            size=[int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))],
        )
    finally:
        cap.release()


def sample_frames(frame_count, fps, start=0.0, end=None, stride=3):
    if frame_count < 1 or not math.isfinite(fps) or fps <= 0 or stride < 1:
        raise ValueError("Invalid frame count, FPS, or sampling stride")
    if not math.isfinite(start) or start < 0 or (end is not None and (not math.isfinite(end) or end <= start)):
        raise ValueError("Require 0 <= start < end")
    duration = frame_count / fps
    if start >= duration or (end is not None and end > duration + 1 / fps):
        raise ValueError(f"Requested interval exceeds the available {duration:.3f} seconds")
    first = math.ceil(start * fps - 1e-9)
    stop = frame_count if end is None else min(frame_count, math.ceil(end * fps - 1e-9))
    frames = np.arange(first, stop, stride, dtype=np.int64)
    if not len(frames):
        raise ValueError("The interval contains no sampled frames")
    return frames


def recording_inputs(recording):
    prefix = Path(recording).expanduser().resolve()
    metadata_path = prefix.with_name(prefix.name + ".json")
    metadata = read_json(metadata_path)
    names = [str(value) for value in metadata["serials"]]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate recording camera serials")
    videos = {name: prefix.with_name(f"{prefix.name}.{name}.mp4") for name in names}
    for path in videos.values():
        if not path.is_file():
            raise FileNotFoundError(path)
    return prefix, metadata_path, metadata, videos


def check_synchronization(metadata, names, frames, tolerance_ms):
    columns = [[str(v) for v in metadata["serials"]].index(name) for name in names]
    timestamps = np.asarray(metadata["timestamps"], dtype=np.int64)
    ids = np.asarray(metadata["frame_id_abs"], dtype=np.int64)
    if frames[-1] >= min(len(timestamps), len(ids)):
        raise ValueError("Recording metadata is shorter than the selected video interval")
    if not np.all(np.diff(ids[frames[0] : frames[-1] + 1, columns], axis=0) == 1):
        raise ValueError("Frame ID gaps require synchronization before processing")
    selected = timestamps[frames][:, columns]
    spread = np.ptp(selected, axis=1) / 1e6
    if float(spread.max()) > tolerance_ms:
        raise ValueError(f"Camera timestamp spread {spread.max():.3f} ms exceeds {tolerance_ms} ms")
    return selected, float(spread.max())


def detect(args):
    if args.calibration_dir is None:
        raise ValueError("detect requires --calibration-dir")
    paths = sorted(args.calibration_dir.expanduser().resolve().glob("*.mp4"))
    groups = {}
    for path in paths:
        if "." in path.stem:
            base, serial = path.stem.rsplit(".", 1)
            groups.setdefault(base, {})[serial] = path
    base = args.calibration_base
    if base is None:
        if len(groups) != 1:
            raise ValueError("Select one calibration recording with --calibration-base")
        base = next(iter(groups))
    if base not in groups or len(groups[base]) < 2:
        raise ValueError("Calibration needs at least two camera videos")
    videos = dict(sorted(groups[base].items()))
    infos = {name: video_info(path) for name, path in videos.items()}
    if np.ptp([i["fps"] for i in infos.values()]) > 0.01:
        raise ValueError("Calibration video playback rates differ")
    frames = np.arange(0, min(i["frames"] for i in infos.values()), args.calibration_step)
    meta_path = args.calibration_dir / f"{base}.json"
    if meta_path.exists():
        check_synchronization(read_json(meta_path), list(videos), frames, args.sync_tolerance_ms)
    board_config = dict(
        columns=args.board_cols, rows=args.board_rows, marker_ratio=args.marker_ratio, dictionary="DICT_6X6_250", square_mm=args.square_mm
    )
    manifest = dict(
        base=base, cameras=list(videos), board=board_config, files=[file_info(path) for path in videos.values()], step=args.calibration_step
    )
    manifest["signature"] = digest(manifest)
    manifest_path = args.output / "board_manifest.json"
    if manifest_path.exists() and read_json(manifest_path).get("signature") == manifest["signature"]:
        if all((args.output / f"board_{name}.npz").exists() for name in videos):
            print("Using matching board-detection cache", flush=True)
            return
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)

    def one(name):
        board = cv2.aruco.CharucoBoard((args.board_cols, args.board_rows), 1.0, args.marker_ratio, dictionary)
        detector = cv2.aruco.CharucoDetector(board)
        cap = open_video(videos[name])
        points = np.full((len(frames), (args.board_cols - 1) * (args.board_rows - 1), 2), np.nan, np.float32)
        try:
            for index, frame in enumerate(frames):
                ok, image = sequential_frame(cap, int(frame))
                if not ok:
                    raise ValueError(f"Cannot decode calibration frame {frame}: {name}")
                gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
                corners, ids, _, _ = detector.detectBoard(gray)
                if ids is not None and len(ids) >= 8:
                    points[index, ids.ravel()] = corners[:, 0]
        finally:
            cap.release()
        save_npz(args.output / f"board_{name}.npz", frames=frames, points=points, size=infos[name]["size"])
        print(name, "usable board frames", int((np.isfinite(points[..., 0]).sum(1) >= 8).sum()), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(one, videos))
    dump(manifest_path, manifest)


def calibrate(args):
    from multi_camera.analysis.calibration import calibrate_bundle

    manifest = read_json(args.output / "board_manifest.json")
    config = manifest["board"]
    scale = config["square_mm"] or 1.0
    parsers = []
    for name in manifest["cameras"]:
        with np.load(args.output / f"board_{name}.npz") as data:
            valid = np.isfinite(data["points"][..., 0])
            keep = valid.sum(1) >= 8
            if not keep.any():
                raise ValueError(f"No usable calibration board detections for {name}")
            points = data["points"][keep]
            objp = np.zeros(((config["columns"] - 1) * (config["rows"] - 1), 3), np.float32)
            objp[:, :2] = np.mgrid[0 : config["columns"] - 1, 0 : config["rows"] - 1].T.reshape(-1, 2) * scale
            parsers.append(
                SimpleNamespace(
                    rows=config["rows"],
                    cols=config["columns"],
                    square_size=scale,
                    marker_size=scale * config["marker_ratio"],
                    marker_bits=6,
                    objp=objp,
                    shape=(int(data["size"][1]), int(data["size"][0]), 3),
                    frames=data["frames"][keep].tolist(),
                    corners=[p[v][:, None].astype(np.float32) for p, v in zip(points, valid[keep])],
                    ids=[np.flatnonzero(v).astype(np.int32)[:, None] for v in valid[keep]],
                )
            )
    np.random.seed(42)
    error, cameras = calibrate_bundle(parsers, camera_names=manifest["cameras"], charuco=True, n_iters=4, n_samp_iter=150, n_samp_full=350)
    if not np.isfinite(error) or error > args.max_calibration_error:
        raise ValueError(f"Calibration fitting error {error} px exceeds the configured limit")
    calibration = dict(
        camera_names=manifest["cameras"],
        cameras=cameras,
        board=config,
        reprojection_error_px=float(error),
        square_mm=config["square_mm"],
        units="mm" if config["square_mm"] else "board_square",
        coordinate_frame="camera_0",
        detection_signature=manifest["signature"],
    )
    dump(args.output / "calibration.json", calibration)


def calibration(args):
    detect(args)
    calibrate(args)


def load_calibration(args):
    path = args.calibration_file or (args.output / "calibration.json")
    data = read_json(path)
    if len(data["camera_names"]) != len(data["cameras"]) or len(data["camera_names"]) < 2:
        raise ValueError("Invalid calibration camera list")
    if path.resolve() != (args.output / "calibration.json").resolve():
        dump(args.output / "calibration.json", data)
    return data


def select_person(result, policy="single"):
    if result.keypoints is None or len(result.boxes) == 0:
        return None
    if len(result.boxes) > 1 and policy == "single":
        raise ValueError("Multiple people detected: supply --rois or explicitly select --person-policy highest-confidence")
    return int(result.boxes.conf.argmax().item())


def poses(args):
    from ultralytics import YOLO
    import ultralytics
    import torch

    if args.recording is None:
        raise ValueError("poses requires --recording /path/to/recording_base")
    if not args.model.is_file():
        raise FileNotFoundError(f"{args.model}; run scripts/setup_pose.sh or pass --model")
    cal = load_calibration(args)
    prefix, meta_path, metadata, videos = recording_inputs(args.recording)
    names = cal["camera_names"]
    if args.camera and args.camera not in names:
        raise ValueError(f"Unknown camera {args.camera}")
    if any(name not in videos for name in names):
        raise ValueError("Some calibrated cameras have no recording video")
    infos = {name: video_info(path) for name, path in videos.items()}
    rates = [i["fps"] for i in infos.values()]
    if np.ptp(rates) > 0.01:
        raise ValueError("Recording playback rates differ")
    fps = rates[0]
    frames = sample_frames(min(i["frames"] for i in infos.values()), fps, args.start, args.end, args.stride)
    timestamps, spread = check_synchronization(metadata, names, frames, args.sync_tolerance_ms)
    rois = read_json(args.rois) if args.rois else {}
    unknown = set(rois) - set(names)
    if unknown:
        raise ValueError(f"Unknown camera serials in ROI file: {sorted(unknown)}")
    device = args.device
    if device == "auto":
        device = "0" if torch.cuda.is_available() else "cpu"
    if device != "cpu" and not torch.cuda.is_available():
        raise ValueError("CUDA requested but unavailable; use --device cpu or a guppy GPU allocation")
    model = None
    model_info = dict(file=file_info(args.model), sha256=file_hash(args.model), ultralytics=ultralytics.__version__)
    keypoints = np.full((len(names), len(frames), 17, 3), np.nan, np.float32)
    boxes = np.full((len(names), len(frames), 4), np.nan, np.float32)
    for cam, name in enumerate(names):
        if args.camera and name != args.camera:
            continue
        if infos[name]["size"] != cal["cameras"][cam]["size"]:
            raise ValueError(f"Calibration and video resolution differ for {name}")
        roi = rois.get(name, [0.0, 0.0, 1.0, 1.0])
        if roi is not None and (len(roi) != 4 or not (0 <= roi[0] < roi[2] <= 1 and 0 <= roi[1] < roi[3] <= 1)):
            raise ValueError(f"Invalid normalized ROI for {name}")
        signature = digest(
            dict(
                video=file_info(videos[name]),
                metadata=file_hash(meta_path),
                calibration=digest(cal),
                model=model_info,
                frames=frames.tolist(),
                roi=roi,
                imgsz=args.imgsz,
                batch_size=args.batch_size,
                confidence=args.detection_conf,
                person_policy=args.person_policy,
                device=device,
                layout="coco17",
            )
        )
        cache = args.output / f"poses2d_{name}.npz"
        completed = 0
        if cache.exists():
            with np.load(cache, allow_pickle=False) as data:
                if "signature" not in data or str(data["signature"]) != signature:
                    raise ValueError(f"Incompatible pose cache {cache}; use a new output directory")
                keypoints[cam], boxes[cam] = data["points"], data["boxes"]
                completed = int(data["completed"])
        if completed == len(frames):
            print(name, "loaded matching YOLO checkpoint", flush=True)
            continue
        width, height = infos[name]["size"]

        def checkpoint(count):
            save_npz(cache, points=keypoints[cam], boxes=boxes[cam], completed=count, frames=frames, signature=signature, joint_names=JOINT_NAMES)

        if roi is None:
            checkpoint(len(frames))
            continue
        if model is None:
            model = YOLO(str(args.model), task="pose")
        x0, y0, x1, y1 = (np.array(roi) * [width, height, width, height]).astype(int)
        cap = open_video(videos[name])
        try:
            for first in range(completed, len(frames), args.batch_size):
                stop = min(first + args.batch_size, len(frames))
                images = []
                for frame in frames[first:stop]:
                    ok, image = sequential_frame(cap, int(frame))
                    if not ok:
                        raise ValueError(f"Missing frame {frame} in camera {name}")
                    images.append(image[y0:y1, x0:x1])
                results = model.predict(images, device=device, imgsz=args.imgsz, conf=args.detection_conf, verbose=False, rect=False)
                for index, result in enumerate(results, first):
                    try:
                        person = select_person(result, args.person_policy)
                    except ValueError:
                        cv2.imwrite(str(args.output / f"ambiguous_{name}_{frames[index]}.jpg"), result.plot())
                        raise
                    if person is None:
                        continue
                    xy = result.keypoints.xy[person].cpu().numpy().copy()
                    confidence = result.keypoints.conf[person].cpu().numpy().copy()
                    if xy.shape != (17, 2):
                        raise ValueError("The pose model must use the 17 COCO human keypoints")
                    missing = (xy == 0).all(1) | ~np.isfinite(xy).all(1)
                    confidence[missing] = 0
                    xy[missing] = np.nan
                    xy += [x0, y0]
                    keypoints[cam, index] = np.c_[xy, confidence]
                    box = result.boxes.xyxy[person].cpu().numpy().copy()
                    boxes[cam, index] = box + [x0, y0, x0, y0]
                if stop == len(frames) or stop // 300 != first // 300:
                    checkpoint(stop)
                    print(name, f"{stop}/{len(frames)} YOLO frames", flush=True)
        finally:
            cap.release()
    if args.camera:
        if args.camera not in names:
            raise ValueError(f"Unknown camera {args.camera}")
        return
    save_npz(
        args.output / "poses2d.npz",
        points=keypoints,
        boxes=boxes,
        frames=frames,
        camera_names=names,
        sizes=[infos[n]["size"] for n in names],
        fps=fps / args.stride,
        source_fps=fps,
        source_times_seconds=frames / fps,
        acquisition_timestamps_ns=timestamps,
        joint_names=JOINT_NAMES,
        joint_layout="coco17",
    )
    dump(
        args.output / "run_input.json",
        dict(
            recording=str(prefix),
            start_seconds=args.start,
            end_seconds=args.end,
            environment=args.environment,
            sample_stride=args.stride,
            source_fps=fps,
            output_fps=fps / args.stride,
            frames=len(frames),
            camera_names=names,
            display_camera_names=list(videos),
            uncalibrated_views=sorted(set(videos) - set(names)),
            max_timestamp_spread_ms=spread,
            pose_method="Ultralytics YOLO pose",
            model=model_info,
            device=device,
            joint_layout="coco17",
            joint_names=JOINT_NAMES,
            rois=rois,
            person_policy=args.person_policy,
        ),
    )


def triangulate_sample(observations, cameras, min_views=2, confidence=0.5, max_error=20.0, min_angle=3.0):
    """Robust confidence-weighted DLT with parallax, cheirality and reprojection checks."""
    from itertools import combinations

    count = len(cameras)
    valid = np.flatnonzero(np.isfinite(observations).all(1) & (observations[:, 2] >= confidence))
    empty = (np.full(3, np.nan), np.full(count, np.nan), np.zeros(count, bool))
    if len(valid) < min_views:
        return empty
    rotation = np.array([cv2.Rodrigues(np.asarray(c["rotation"], float))[0] for c in cameras])
    translation = np.array([c["translation"] for c in cameras], float)
    projection = np.concatenate([rotation, translation[..., None]], axis=2)
    centers = -np.einsum("cji,cj->ci", rotation, translation)
    normalized = np.full((count, 2), np.nan)
    for c in valid:
        camera = cameras[c]
        normalized[c] = cv2.undistortPoints(
            observations[c, :2][None, None], np.array(camera["matrix"], float), np.array(camera["distortions"], float)
        )[0, 0]

    def solve(indices):
        rows = []
        for c in indices:
            u, v = normalized[c]
            weight = math.sqrt(float(observations[c, 2]))
            rows.extend([weight * (u * projection[c, 2] - projection[c, 0]), weight * (v * projection[c, 2] - projection[c, 1])])
        _, _, vt = np.linalg.svd(rows)
        if abs(vt[-1, 3]) < 1e-10:
            return None
        point = vt[-1, :3] / vt[-1, 3]
        return point if np.isfinite(point).all() else None

    def parallax(point, indices):
        for a, b in combinations(indices, 2):
            rays = point - centers[[a, b]]
            denominator = np.prod(np.linalg.norm(rays, axis=1))
            if denominator <= 1e-12:
                continue
            angle = math.degrees(math.acos(float(np.clip(np.dot(*rays) / denominator, -1, 1))))
            if min(angle, 180 - angle) >= min_angle:
                return True
        return False

    def residual(point):
        errors = np.full(count, np.nan)
        for c in valid:
            camera = cameras[c]
            xy, _ = cv2.projectPoints(
                point[None],
                np.array(camera["rotation"], float),
                translation[c],
                np.array(camera["matrix"], float),
                np.array(camera["distortions"], float),
            )
            errors[c] = np.linalg.norm(xy.ravel() - observations[c, :2])
        depth = np.einsum("ci,i->c", rotation[:, 2], point) + translation[:, 2]
        return errors, depth

    best = None
    for pair in combinations(valid, 2):
        point = solve(pair)
        if point is None or not parallax(point, pair):
            continue
        errors, depth = residual(point)
        good = valid[(errors[valid] < max_error) & (depth[valid] > 0)]
        if len(good) < min_views:
            continue
        point = solve(good)
        if point is None or not parallax(point, good):
            continue
        errors, depth = residual(point)
        if (depth[good] <= 0).any() or (errors[good] >= max_error).any():
            continue
        score = (len(good), -float(np.median(errors[good])))
        if best is None or score > best[0]:
            mask = np.zeros(count, bool)
            mask[good] = True
            best = score, point, errors, mask
    return empty if best is None else best[1:]


def reconstruct(args):
    calibration_data = load_calibration(args)
    with np.load(args.output / "poses2d.npz", allow_pickle=False) as data:
        if data["joint_names"].tolist() != JOINT_NAMES or data["camera_names"].tolist() != calibration_data["camera_names"]:
            raise ValueError("Pose schema/camera order does not match the YOLO calibration inputs")
        points, frames, fps = data["points"], data["frames"], float(data["fps"])
    if not 2 <= args.min_views <= len(calibration_data["cameras"]):
        raise ValueError("min-views exceeds the calibrated camera count")
    xyz = np.full((points.shape[1], 17, 3), np.nan)
    errors = np.full(points.shape[:3], np.nan)
    inliers = np.zeros(points.shape[:3], bool)
    for t in range(len(frames)):
        for joint in range(17):
            xyz[t, joint], errors[:, t, joint], inliers[:, t, joint] = triangulate_sample(
                points[:, t, joint], calibration_data["cameras"], args.min_views, args.keypoint_conf, args.max_reprojection_error, args.min_ray_angle
            )
        if (t + 1) % 300 == 0:
            print(f"Triangulated {t+1}/{len(frames)} frames", flush=True)
    save_npz(
        args.output / "pose3d.npz",
        keypoints3d=xyz,
        frames=frames,
        fps=fps,
        joint_names=JOINT_NAMES,
        joint_layout="coco17",
        camera_names=calibration_data["camera_names"],
        inliers=inliers,
        reprojection_error_px=errors,
        units=calibration_data["units"],
    )
    accepted = errors[inliers]
    good = np.isfinite(xyz[..., 0])
    dump(
        args.output / "quality.json",
        dict(
            pose_method="YOLO/COCO-17",
            accepted_joint_samples=int(good.sum()),
            possible_joint_samples=int(good.size),
            frames=len(frames),
            frames_with_any_3d=int(good.any(1).sum()),
            frames_without_3d=int((~good.any(1)).sum()),
            median_joints_per_frame=float(np.median(good.sum(1))),
            median_inlier_reprojection_px=float(np.median(accepted)) if accepted.size else None,
            p95_inlier_reprojection_px=float(np.percentile(accepted, 95)) if accepted.size else None,
            minimum_views=args.min_views,
            keypoint_confidence=args.keypoint_conf,
            max_reprojection_px=args.max_reprojection_error,
            minimum_ray_angle_degrees=args.min_ray_angle,
        ),
    )
    if not accepted.size:
        raise ValueError("No joints passed 3D checks; inspect detection coverage and calibration")


def display_coordinates(xyz, calibration_data, reference=None):
    """Apply only an explicitly supplied reference; never infer a room's floor."""
    if reference is None:
        return (
            np.stack([xyz[..., 0], xyz[..., 2], -xyz[..., 1]], axis=-1),
            ["camera X", "camera Z", "-camera Y"],
            "Camera frame; vertical/floor not estimated",
        )
    data = read_json(reference)
    rotation = np.asarray(data["rotation_camera0_to_display"], float)
    origin = np.asarray(data["origin_camera0"], float)
    if rotation.shape != (3, 3) or origin.shape != (3,) or not np.isfinite(rotation).all() or not np.isfinite(origin).all():
        raise ValueError("Invalid display reference matrix/origin")
    if not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-5) or not np.isclose(np.linalg.det(rotation), 1, atol=1e-5):
        raise ValueError("Display rotation must be orthonormal and right handed")
    if data.get("units", calibration_data["units"]) != calibration_data["units"]:
        raise ValueError("Display reference units differ from calibration")
    if data.get("calibration_signature", digest(calibration_data)) != digest(calibration_data):
        raise ValueError("Display reference belongs to another calibration")
    return (
        (xyz - origin) @ rotation.T,
        data.get("axis_labels", ["display X", "display Y", "display Z"]),
        data.get("reference_text", "User-supplied reference frame"),
    )


def find_ffmpeg(value=None):
    if value:
        resolved = shutil.which(str(value))
        if resolved:
            return resolved
        raise FileNotFoundError(value)
    resolved = shutil.which("ffmpeg")
    if resolved:
        return resolved
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def draw_segment(image, a, b, color, thickness):
    endpoints = np.array([a, b])
    if not np.isfinite(endpoints).all() or np.max(np.abs(endpoints)) > 1e7:
        return
    p, q = [tuple(int(v) for v in np.rint(x)) for x in endpoints]
    visible, p, q = cv2.clipLine((0, 0, image.shape[1], image.shape[0]), p, q)
    if visible:
        cv2.line(image, p, q, color, thickness, cv2.LINE_AA)


def render(args):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from mpl_toolkits.mplot3d import proj3d

    cal = load_calibration(args)
    info = read_json(args.output / "run_input.json")
    _, _, _, videos = recording_inputs(info["recording"])
    with np.load(args.output / "poses2d.npz", allow_pickle=False) as data:
        points, frames, fps, source_fps = data["points"], data["frames"], float(data["fps"]), float(data["source_fps"])
        names = data["camera_names"].tolist()
        if data["joint_names"].tolist() != JOINT_NAMES:
            raise ValueError("Rendering requires YOLO/COCO-17 data")
    with np.load(args.output / "pose3d.npz", allow_pickle=False) as data:
        xyz = data["keypoints3d"]
        if not np.array_equal(data["frames"], frames) or data["joint_names"].tolist() != JOINT_NAMES:
            raise ValueError("2D and 3D frame/schema mismatch")
    transformed, labels, reference_text = display_coordinates(xyz, cal, args.display_frame)
    if args.render_start == 0:
        save_npz(args.output / "pose3d_display.npz", keypoints3d=transformed, frames=frames, joint_names=JOINT_NAMES, fps=fps, units=cal["units"])
    end = min(len(frames), args.render_start + args.render_count) if args.render_count else len(frames)
    if not 0 <= args.render_start < end:
        raise ValueError("Invalid rendering sample interval")
    rows = math.ceil(len(videos) / args.columns)
    left_width, plot_height = args.columns * 480, rows * 300
    height, width = plot_height + 60, left_width + 700
    suffix = f"_part_{args.render_start:06d}" if args.render_count else ""
    target = args.output / f"pose_all_views_3d{suffix}.mp4"
    raw = args.output / f".render_raw{suffix}.mp4"
    writer = cv2.VideoWriter(str(raw), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    if not writer.isOpened():
        raise ValueError(f"Cannot open video writer: {raw}")
    finite = transformed[np.isfinite(transformed[..., 0])]
    if not len(finite):
        writer.release()
        raise ValueError("No finite 3D coordinates to render")
    extent = np.percentile(finite, [2, 98], axis=0)
    head = transformed[:, 0]
    head = head[np.isfinite(head).all(1)]
    if len(head):
        head_extent = np.percentile(head, [0.5, 99.5], axis=0)
        extent[0], extent[1] = np.minimum(extent[0], head_extent[0]), np.maximum(extent[1], head_extent[1])
    center = extent.mean(0)
    span = np.maximum((extent[1] - extent[0]) * 1.5, float(cal.get("square_mm") or 1.0) * 4)
    lower, upper = center - span / 2, center + span / 2
    fig = plt.figure(figsize=(7, plot_height / 100), dpi=100)
    ax = fig.add_subplot(111, projection="3d")
    ax.set(xlim=(lower[0], upper[0]), ylim=(lower[1], upper[1]), zlim=(lower[2], upper[2]), xlabel=labels[0], ylabel=labels[1], zlabel=labels[2])
    ax.set_box_aspect(span)
    ax.view_init(elev=18, azim=-65)
    ax.set_title(f"YOLO pose (17 body joints)\n{reference_text}\nUnits: {cal['units']}")
    fig.canvas.draw()
    background = cv2.cvtColor(np.asarray(fig.canvas.buffer_rgba())[..., :3], cv2.COLOR_RGB2BGR)
    matrix = ax.get_proj()
    captures = {name: open_video(path) for name, path in videos.items()}
    try:
        for index in range(args.render_start, end):
            frame = int(frames[index])
            canvas = np.zeros((height, width, 3), np.uint8)
            for panel, (name, cap) in enumerate(captures.items()):
                ok, image = sequential_frame(cap, frame)
                if not ok:
                    raise ValueError(f"Missing display frame {frame}: {name}")
                small = cv2.resize(image, (480, 300))
                if name in names:
                    cam = names.index(name)
                    camera = cal["cameras"][cam]
                    projected = np.full((17, 2), np.nan)
                    finite_3d = np.isfinite(xyz[index]).all(1)
                    if finite_3d.any():
                        uv, _ = cv2.projectPoints(
                            xyz[index, finite_3d],
                            np.array(camera["rotation"]),
                            np.array(camera["translation"]),
                            np.array(camera["matrix"]),
                            np.array(camera["distortions"]),
                        )
                        projected[finite_3d] = uv[:, 0]
                        rotation = cv2.Rodrigues(np.array(camera["rotation"]))[0]
                        depth = xyz[index] @ rotation[2] + camera["translation"][2]
                        projected[depth <= 0] = np.nan
                    scale = np.array([480 / image.shape[1], 300 / image.shape[0]])
                    for a, b in EDGES:
                        if np.isfinite(points[cam, index, [a, b]]).all() and (points[cam, index, [a, b], 2] >= args.keypoint_conf).all():
                            draw_segment(small, points[cam, index, a, :2] * scale, points[cam, index, b, :2] * scale, (255, 170, 0), 1)
                        draw_segment(small, projected[a] * scale, projected[b] * scale, (0, 255, 0), 2)
                label = name if name in names else f"{name} (uncalibrated)"
                cv2.putText(small, label, (8, 23), 0, 0.55, (0, 255, 255), 2)
                row, col = divmod(panel, args.columns)
                canvas[row * 300 : (row + 1) * 300, col * 480 : (col + 1) * 480] = small
            plot = background.copy()
            p = transformed[index]
            visible = np.isfinite(p).all(1) & (p >= lower).all(1) & (p <= upper).all(1)
            screen = np.zeros((17, 2), int)
            if visible.any():
                px, py, _ = proj3d.proj_transform(*p[visible].T, matrix)
                xy = ax.transData.transform(np.c_[px, py])
                xy[:, 1] = plot_height - xy[:, 1]
                screen[visible] = np.rint(xy).astype(int)
            for a, b in EDGES:
                if visible[a] and visible[b]:
                    cv2.line(plot, tuple(screen[a]), tuple(screen[b]), (153, 169, 24), 3, cv2.LINE_AA)
            for xy in screen[visible]:
                cv2.circle(plot, tuple(xy), 3, (254, 79, 48), -1, cv2.LINE_AA)
            cv2.putText(plot, f"Source {frame/source_fps:.2f} s | joints {visible.sum()}/17", (15, 30), 0, 0.6, (40, 40, 40), 1)
            if not visible.any():
                cv2.putText(plot, "No supported 3D joints", (30, plot_height // 2), 0, 0.7, (40, 40, 180), 2)
            canvas[:plot_height, left_width:] = plot
            cv2.putText(canvas, "GREEN: reprojected 3D | BLUE: YOLO 2D | missing joints omitted", (10, height - 35), 0, 0.55, (255, 255, 255), 1)
            label = f"{Path(info['recording']).name} | source frame {frame} | automatic draft"
            cv2.putText(canvas, label, (10, height - 10), 0, 0.5, (255, 255, 255), 1)
            writer.write(canvas)
    finally:
        writer.release()
        plt.close(fig)
        for cap in captures.values():
            cap.release()
    codec = (
        ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"]
        if args.video_encoder == "h264_nvenc"
        else ["-c:v", "libx264", "-threads", "2", "-crf", "20"]
    )
    subprocess.run(
        [
            find_ffmpeg(args.ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(raw),
            *codec,
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(target),
        ],
        check=True,
    )
    raw.unlink()
    print("Rendered", target, flush=True)
    return target


def run(args):
    """Execute a room-independent session and join bounded render chunks."""

    def state(stage, **extra):
        dump(
            args.output / "run_state.json",
            dict(stage=stage, environment=args.environment, job_id=os.environ.get("SLURM_JOB_ID"), node=os.environ.get("SLURMD_NODENAME"), **extra),
        )
        print("Stage:", stage, flush=True)

    try:
        dump(args.output / "configuration.json", {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()})
        if args.calibration_file:
            load_calibration(args)
        elif args.calibration_dir:
            state("calibration")
            calibration(args)
        else:
            load_calibration(args)
        state("yolo_poses")
        poses(args)
        state("triangulation")
        reconstruct(args)
        with np.load(args.output / "pose3d.npz", allow_pickle=False) as data:
            count = len(data["frames"])
        state("rendering", frames=count)
        starts = list(range(0, count, args.chunk_frames))

        def part(start):
            command = [
                sys.executable,
                str(ROOT / "scripts/pilot.py"),
                "render",
                "--output",
                str(args.output),
                "--render-start",
                str(start),
                "--render-count",
                str(args.chunk_frames),
                "--columns",
                str(args.columns),
                "--keypoint-conf",
                str(args.keypoint_conf),
                "--video-encoder",
                args.video_encoder,
                "--ffmpeg",
                find_ffmpeg(args.ffmpeg),
            ]
            if args.display_frame:
                command.extend(["--display-frame", str(args.display_frame)])
            with (args.output / f"render_{start:06d}.log").open("w") as log:
                subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
            path = args.output / f"pose_all_views_3d_part_{start:06d}.mp4"
            info = video_info(path)
            if info["frames"] != min(args.chunk_frames, count - start):
                raise ValueError(f"Incorrect rendered frame count: {path}")
            return path, info

        parts = {starts[0]: part(starts[0])}
        with ThreadPoolExecutor(max_workers=args.render_workers) as pool:
            futures = {pool.submit(part, start): start for start in starts[1:]}
            for future in as_completed(futures):
                start = futures[future]
                parts[start] = future.result()
                print("Rendered sample", start, flush=True)
        dump(args.output / "render_manifest.json", [dict(start_sample=s, file=parts[s][0].name, **parts[s][1]) for s in starts])

        def quote(path):
            return "'" + str(path.resolve()).replace("'", "'\\''") + "'"

        concat = args.output / "concat.txt"
        concat.write_text("".join(f"file {quote(parts[s][0])}\n" for s in starts))
        target = args.output / "pose_all_views_3d.mp4"
        state("joining")
        ffmpeg = find_ffmpeg(args.ffmpeg)
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(target),
            ],
            check=True,
        )
        info = video_info(target)
        if info["frames"] != count:
            raise ValueError("Final video frame count differs from selected samples")
        state("validation")
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-threads", "2", "-i", str(target), "-f", "null", "-"], check=True)
        dump(args.output / "final_video.json", dict(file=str(target), **info))
        state("complete", output=str(target), frames=count)
    except Exception as error:
        state("failed", error=str(error))
        raise


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["run", "calibration", "detect", "calibrate", "poses", "reconstruct", "render"])
    parser.add_argument("--output", type=Path, required=True)
    calibration_input = parser.add_mutually_exclusive_group()
    calibration_input.add_argument("--calibration-dir", type=Path, help="Directory of BASE.SERIAL.mp4 calibration videos")
    parser.add_argument("--calibration-base", help="Select a base when the directory contains several sessions")
    calibration_input.add_argument("--calibration-file", type=Path, help="Reuse explicit camera calibration JSON")
    parser.add_argument("--recording", type=Path, help="Recording prefix /data/room/BASE without serial or extension")
    parser.add_argument("--environment", default="", help="Optional run label; never selects room-specific code")
    parser.add_argument("--start", type=float, default=0.0, help="Start in encoded-video seconds")
    interval = parser.add_mutually_exclusive_group()
    interval.add_argument("--end", type=float, help="Exclusive end in video seconds; default: full recording")
    interval.add_argument("--duration", type=float, help="Alternative to --end")
    parser.add_argument("--stride", type=int, default=3)
    parser.add_argument("--model", type=Path, default=ROOT / "models/yolo11m-pose.pt")
    parser.add_argument("--device", default="auto", help="auto, cpu, or CUDA device such as 0")
    parser.add_argument("--imgsz", type=int, default=960)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--detection-conf", type=float, default=0.4)
    parser.add_argument("--keypoint-conf", type=float, default=0.5)
    parser.add_argument("--person-policy", choices=["single", "highest-confidence"], default="single")
    parser.add_argument("--rois", type=Path, help="Camera -> normalized [x0,y0,x1,y1] or null JSON")
    parser.add_argument("--camera", help="Process one poses checkpoint; omit to assemble all cameras")
    parser.add_argument("--min-views", type=int, default=2)
    parser.add_argument("--max-reprojection-error", type=float, default=20.0)
    parser.add_argument("--min-ray-angle", type=float, default=3.0)
    parser.add_argument("--sync-tolerance-ms", type=float, default=5.0)
    parser.add_argument("--board-cols", type=int, default=7)
    parser.add_argument("--board-rows", type=int, default=5)
    parser.add_argument("--marker-ratio", type=float, default=0.8)
    parser.add_argument("--square-mm", type=float, help="Measured square size; omit for board-square units")
    parser.add_argument("--calibration-step", type=int, default=10)
    parser.add_argument("--max-calibration-error", type=float, default=2.0)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--display-frame", type=Path, help="Explicit reference JSON; no hard-coded room landmarks")
    parser.add_argument("--columns", type=int, default=2)
    parser.add_argument("--ffmpeg", help="FFmpeg executable; defaults to PATH or project environment bundled binary")
    parser.add_argument("--video-encoder", choices=["libx264", "h264_nvenc"], default="libx264")
    parser.add_argument("--chunk-frames", type=int, default=300)
    parser.add_argument("--render-workers", type=int, default=3)
    parser.add_argument("--render-start", type=int, default=0)
    parser.add_argument("--render-count", type=int)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.output = args.output.expanduser().resolve()
    for name in ["calibration_dir", "calibration_file", "recording", "model", "rois", "display_frame"]:
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.expanduser().resolve())
    if args.duration is not None:
        args.end = args.start + args.duration
    if not math.isfinite(args.start) or args.start < 0 or (args.end is not None and (not math.isfinite(args.end) or args.end <= args.start)):
        parser.error("Require 0 <= start < end")
    for name in ["stride", "batch_size", "imgsz", "calibration_step", "workers", "columns", "chunk_frames", "render_workers"]:
        if getattr(args, name) < 1:
            parser.error(f"{name} must be positive")
    if args.board_cols < 3 or args.board_rows < 3 or not 0 < args.marker_ratio < 1:
        parser.error("Invalid ChArUco dimensions or marker ratio")
    if args.square_mm is not None and (not math.isfinite(args.square_mm) or args.square_mm <= 0):
        parser.error("square-mm must be positive")
    if args.stage in ["run", "poses"] and args.recording is None:
        parser.error("--recording is required for run/poses")
    if args.camera and args.stage != "poses":
        parser.error("--camera is only valid for poses")
    for name in ["detection_conf", "keypoint_conf"]:
        if not 0 <= getattr(args, name) <= 1:
            parser.error(f"{name} must be between 0 and 1")
    if args.min_views < 2 or args.min_ray_angle <= 0 or args.max_reprojection_error <= 0 or args.render_start < 0:
        parser.error("Invalid reconstruction/rendering threshold")
    if args.render_count is not None and args.render_count < 1:
        parser.error("render-count must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    cv2.setNumThreads(2)
    globals()[args.stage](args)
