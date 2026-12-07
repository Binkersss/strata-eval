#!/bin/bash
# Full evaluation as a Slurm batch job, on a whole (exclusive) 2-socket node.
#
#   sbatch run.sbatch                          # full matrix, default reps
#   sbatch run.sbatch --reps 20 --trace-reps 5 # more reps
#   sbatch run.sbatch --bench old_into_far,frag
#   sbatch -p <partition> -w <node> run.sbatch ...
#
# Arguments are passed to run.py. The job's own log is slurm-<jobid>.out;
# results go to results/<timestamp>/ as usual, one line per finished run, so
# a job cut off by the time limit still leaves analysable results.
#
#SBATCH --job-name=strata-eval
#SBATCH --nodes=1
#SBATCH --exclusive
#SBATCH --time=2-00:00:00
#SBATCH --output=slurm-%j.out

set -euo pipefail
cd "${SLURM_SUBMIT_DIR:-$(dirname "$0")}"

# The conda env holds opam, libnuma and numactl (README.md).
eval "$(conda shell.bash hook)"
conda activate ./.conda
export OPAMROOT=$PWD/.opam

echo "node $(hostname), job ${SLURM_JOB_ID:-none}, $(date)"
numactl -H | head -3
exec python3 -u ./run.py --f 1,0 "$@"
