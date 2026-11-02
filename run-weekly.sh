#!/bin/sh
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
"$script_dir/run-scheduled.sh" check
# The deployer accepts only fresh successful results for its own profiles.
# Let an unaffected firmware group proceed if another group's build failed.
build_status=0
"$script_dir/run-scheduled.sh" build || build_status=$?
rollout_status=0
python3 -B "$script_dir/rollout.py" || rollout_status=$?
if [ "$build_status" -ne 0 ]; then
  exit "$build_status"
fi
exit "$rollout_status"
