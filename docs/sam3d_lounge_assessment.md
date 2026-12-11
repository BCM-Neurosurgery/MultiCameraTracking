# SAM 3D Body for the lounge recording

SAM 3D Body can supply a full body mesh for the right-hand panel of the
eight-camera video. It is not yet a validated replacement for calibrated
multi-camera reconstruction on this recording.

## What is already available locally

- Reference implementation: `/scratch/timonmerk/sam-3d-body`.
- Optimized implementation and a video runner: `/scratch/timonmerk/fastsm3dbody`.
- DINOv3 checkpoint and MHR assets: `fastsm3dbody/checkpoints/sam-3d-body-dinov3`.
  The model checkpoint is approximately 2 GB, and `mhr_model.pt` is approximately
  664 MB. Both resolve to existing local files.
- A Python environment with PyTorch, the detector, and mesh rendering packages:
  `/scratch/timonmerk/miniconda3/envs/sam_3d_body`.
- Experimental learned multi-view MHR-to-SMPL fusion and smoothing checkpoints
  exist in the optimized implementation.

The active execution environment has no usable CUDA device. PyTorch reports
`torch.cuda.is_available() == False`, and a CUDA allocation fails with
`Found no NVIDIA driver on your system`. The reference estimator sends input
batches directly to CUDA, and model inference contains additional `.cuda()`
operations. Consequently, setting `device='cpu'` alone is insufficient. No SAM
mesh inference has been run for this lounge recording in this session.

## What changes compared with the skeleton

The [official implementation](https://github.com/facebookresearch/sam-3d-body)
describes a single-image full-body mesh estimator using the Momentum Human Rig.
It accepts optional image masks and keypoint prompts. Its estimator also accepts
camera intrinsics and exports vertices, 3D joints, camera translation, and body
parameters. These are useful integration points.

For this recording, a complete-looking mesh can include inferred limbs behind
the sofa or blanket. Visual completeness does not establish the accuracy of
those hidden joints. Independently processing each frame and camera also does
not enforce one consistent body shape, temporal motion, or location in the room.

The existing optimized multi-view runner is not a direct six-camera calibrated
replacement. Its publisher expects exactly two cameras. Its fusion preprocessor
centers each sampled body mesh, and therefore removes camera translation before
learned fusion. The fusion output alone does not preserve the person's standing,
sitting, or lying height relative to the room. The raw video runner also uses
TensorRT engines and CUDA acceleration; those are not CPU execution paths.

## Practical integration and validation

1. On a CUDA-capable runtime, evaluate a short set of standing, sitting, and lying
   frames from `TRBD001_DATE_TIME`. Reuse the existing local checkpoints.
   Start with the sofa-facing calibrated cameras, rather than room-facing views
   where the person is outside the image.
2. Undistort the selected input views and provide their corresponding intrinsic
   matrices. Preserve source frame numbers and person identity across views.
3. Render each predicted mesh back onto its source image. Compare poses from
   multiple cameras, especially hips, knees, and shoulders during transitions.
4. Map compatible MHR joints to the observed multi-camera joints, then estimate
   or refine mesh scale, orientation, root translation, and articulated pose
   against the calibrated views. Do not replace world translation by per-frame
   centering. Where observations are insufficient, retain an uncertainty flag.
5. Use one consistent body shape and temporal regularization across the clip.
   Check that smoothing does not remove real standing/sitting transitions.
6. Render the mesh into the existing fixed upright display frame, with all eight
   camera views beside it. Keep source videos, measured multi-view keypoints,
   and inferred mesh parameters as separate export artifacts.

The printed square size still needs confirmation before reporting calibrated
distances in millimeters. The current estimated upright reference is tabletop
level, not a measured floor plane. These limitations apply to a SAM mesh aligned
to the current calibration as well as to the existing skeleton.

Recommended next experiment: compare a short SAM mesh render against the
multi-camera skeleton on a GPU before committing to a full-video SAM replacement.
The full-video skeleton rendering can proceed on the current CPU runtime.
