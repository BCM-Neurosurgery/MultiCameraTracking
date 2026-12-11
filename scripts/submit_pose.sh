#!/usr/bin/env bash
# Scheduler arguments precede --; all following arguments reach the Python CLI unchanged.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
partition=guppy
cpus=12
memory=32G
walltime=02:00:00
job_name=yolo-pose
stage=run
cpu=false
dry_run=false
dependency=''
while (($#)); do
    case "$1" in
        --cpu) cpu=true; partition=Universal; shift ;;
        --dry-run) dry_run=true; shift ;;
        --partition) partition="$2"; shift 2 ;;
        --cpus) cpus="$2"; shift 2 ;;
        --memory) memory="$2"; shift 2 ;;
        --time) walltime="$2"; shift 2 ;;
        --job-name) job_name="$2"; shift 2 ;;
        --stage) stage="$2"; shift 2 ;;
        --dependency) dependency="$2"; shift 2 ;;
        --help|-h)
            echo 'Usage: submit_pose.sh [--dry-run] [--cpu] [--stage run|calibration] [--partition NAME]'
            echo '       [--cpus N] [--memory 32G] [--time 02:00:00] [--job-name NAME]'
            echo '       [--dependency afterok:JOBID] -- PIPELINE_ARGUMENTS'
            exit 0 ;;
        --) shift; break ;;
        *) echo "Unknown scheduler option: $1; use -- before pipeline arguments" >&2; exit 2 ;;
    esac
done
if [[ "$stage" != run && "$stage" != calibration ]]; then
    echo '--stage must be run or calibration' >&2; exit 2
fi
if ! $cpu && [[ "$partition" != guppy ]]; then
    echo 'GPU jobs must use --partition guppy.' >&2; exit 2
fi
export MULTIVIEW_POSE_ROOT="$ROOT"
mkdir -p "$ROOT/outputs/slurm"
options=(--export=ALL --parsable --job-name="$job_name" --partition="$partition" --cpus-per-task="$cpus"
         --mem="$memory" --time="$walltime" --qos="${SLURM_QOS:-default_tier}"
         --chdir="$ROOT" --output="$ROOT/outputs/slurm/%x_%j.log" --error="$ROOT/outputs/slurm/%x_%j.err")
if ! $cpu; then options+=(--gres=mps:l40:100); fi
if [[ -n "$dependency" ]]; then options+=(--dependency="$dependency"); fi
wrapper="$ROOT/scripts/run_pose.sh"
if [[ "$stage" == calibration ]]; then wrapper="$ROOT/scripts/run_calibration.sh"; fi
pipeline_args=("$@")
if $cpu; then pipeline_args+=(--device cpu); fi
if $dry_run; then
    printf '%q ' sbatch "${options[@]}" "$wrapper" "${pipeline_args[@]}"
    printf '\n'
    exit 0
fi
exec sbatch "${options[@]}" "$wrapper" "${pipeline_args[@]}"
