"""Behavioral checks for the room-independent YOLO workflow."""

import json
import subprocess
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from multi_camera.analysis.multiview_pose import (
    ROOT,
    JOINT_NAMES,
    digest,
    display_coordinates,
    sample_frames,
    select_person,
    triangulate_sample,
)


def cameras():
    return [
        dict(
            matrix=[[900.0, 0, 640], [0, 900.0, 360], [0, 0, 1]],
            distortions=[0.0] * 5,
            rotation=[0.0, 0, 0],
            translation=[-x, 0.0, 0.0],
            size=[1280, 720],
        )
        for x in [0.0, 1.0, 2.0, 3.0]
    ]


def observations(point, cams):
    values = []
    for cam in cams:
        xy, _ = cv2.projectPoints(
            np.array(point, float)[None],
            np.array(cam["rotation"]),
            np.array(cam["translation"]),
            np.array(cam["matrix"]),
            np.array(cam["distortions"]),
        )
        values.append([*xy.ravel(), 0.95])
    return np.array(values)


def test_sampling_uses_measured_fps_and_full_recording_by_default():
    assert len(sample_frames(18000, 29.995)) == 6000
    assert sample_frames(18000, 29.995)[-1] == 17997
    assert np.array_equal(sample_frames(100, 25.0, start=1, end=2, stride=4), np.arange(25, 50, 4))
    with pytest.raises(ValueError, match="exceeds"):
        sample_frames(100, 25.0, end=5)
    with pytest.raises(ValueError):
        sample_frames(100, 25.0, start=2, end=1)


def test_dlt_recovers_metric_point_and_rejects_outlier_camera():
    cams = cameras()
    truth = np.array([0.4, 0.3, 5.0])
    data = observations(truth, cams)
    data[3, :2] += [180, -240]
    xyz, error, inliers = triangulate_sample(data, cams, min_views=3, max_error=5)
    assert np.allclose(xyz, truth, atol=1e-8)
    assert inliers.tolist() == [True, True, True, False]
    assert np.max(error[inliers]) < 1e-7


def test_geometry_rejects_behind_camera_and_low_parallax():
    cams = cameras()
    assert np.isnan(triangulate_sample(observations([0.1, 0.2, -5.0], cams), cams)[0]).all()
    assert np.isnan(triangulate_sample(observations([0.1, 0.2, 50000.0], cams), cams)[0]).all()
    data = observations([0.1, 0.2, 5.0], cams)
    data[:, 2] = 0.1
    assert np.isnan(triangulate_sample(data, cams)[0]).all()


def test_reference_is_explicit_and_preserves_motion(tmp_path):
    xyz = np.array([[[1.0, 2.0, 3.0]], [[1.0, 2.0, 5.0]]])
    cal = {"units": "board_square"}
    transformed, _, label = display_coordinates(xyz, cal)
    assert "not estimated" in label
    assert transformed[0, 0, 2] == transformed[1, 0, 2]  # Camera-Y display, not guessed gravity.
    frame = tmp_path / "frame.json"
    frame.write_text(
        json.dumps(
            dict(rotation_camera0_to_display=np.eye(3).tolist(), origin_camera0=[0, 0, 0], units="board_square", calibration_signature=digest(cal))
        )
    )
    transformed, _, _ = display_coordinates(xyz, cal, frame)
    assert transformed[1, 0, 2] - transformed[0, 0, 2] == 2
    with pytest.raises(ValueError, match="units"):
        display_coordinates(xyz, {"units": "mm"}, frame)


def test_multiple_people_require_explicit_selection_policy():
    class Scores:
        def argmax(self):
            return SimpleNamespace(item=lambda: 1)

    class Boxes:
        conf = Scores()

        def __len__(self):
            return 2

    result = SimpleNamespace(boxes=Boxes(), keypoints=object())
    with pytest.raises(ValueError, match="Multiple people"):
        select_person(result)
    assert select_person(result, "highest-confidence") == 1


def test_submission_preserves_paths_and_guppy_constraint():
    script = ROOT / "scripts/submit_pose.sh"
    args = ["--output", "/tmp/run with spaces", "--recording", "/data/room/my recording", "--duration", "2"]
    result = subprocess.run(["bash", str(script), "--dry-run", "--", *args], capture_output=True, text=True, check=True)
    import shlex

    command = shlex.split(result.stdout)
    assert "--partition=guppy" in command and "--gres=mps:l40:100" in command
    assert command[-len(args) :] == args
    bad = subprocess.run(["bash", str(script), "--dry-run", "--partition", "Universal", "--", *args], capture_output=True)
    assert bad.returncode != 0


def test_coco17_contract():
    assert len(JOINT_NAMES) == 17
    assert JOINT_NAMES[5] == "left_shoulder"
    assert JOINT_NAMES[16] == "right_ankle"


def test_modern_charuco_detector_recovers_generated_board():
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)
    board = cv2.aruco.CharucoBoard((7, 5), 1.0, 0.8, dictionary)
    image = board.generateImage((700, 500), marginSize=20)
    corners, ids, _, _ = cv2.aruco.CharucoDetector(board).detectBoard(image)
    assert len(corners) == 24
    assert sorted(ids.ravel()) == list(range(24))


def test_wrapper_runs_from_slurm_spool_location(tmp_path):
    import os
    import sys

    spool = tmp_path / "slurm_script"
    spool.write_text((ROOT / "scripts/run_pose.sh").read_text())
    result = subprocess.run(
        ["bash", str(spool), "--help"],
        cwd=tmp_path,
        env=dict(os.environ, MULTIVIEW_POSE_ROOT=str(ROOT), POSE_PYTHON=sys.executable),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--calibration-dir" in result.stdout and "--recording" in result.stdout


def test_interrupted_checkpoint_preserves_last_good_file(tmp_path, monkeypatch):
    from multi_camera.analysis.multiview_pose import save_npz

    target = tmp_path / "checkpoint.npz"
    save_npz(target, completed=300)

    def fail(path, **values):
        with open(path, "wb") as stream:
            stream.write(b"interrupted archive")
        raise RuntimeError("preempted")

    monkeypatch.setattr(np, "savez_compressed", fail)
    with pytest.raises(RuntimeError, match="preempted"):
        save_npz(target, completed=600)
    with np.load(target) as data:
        assert int(data["completed"]) == 300
    assert not list(tmp_path.glob(".*.tmp.npz"))
