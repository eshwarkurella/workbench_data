#!/usr/bin/env bash
# Daily DL dump -> DHMS database. The steps run in order; when one fails, the rest (so also the push) does not run.
#   bash run_daily.sh dic_prod            # export, map, check, dry run: nothing written to the DHMS database
#   bash run_daily.sh dic_prod --apply    # the same, then the push is committed
# Log: <S3_ROOT>/logs/<env>/year=…/month=…/day=…/run_daily_<time>.log, the newest one also as <S3_ROOT>/logs/<env>/latest.log;
# the push report (dl_push_<time>.json) goes next to it. The local copies are deleted once they are in S3; when the upload
# fails they stay in logs/ and reports/, and the next run uploads the logs. Last line: SUCCESS, or FAILED at <step>.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

ENVNAME="${1:-}"
APPLY="${2:-}"
if [ -z "$ENVNAME" ] || { [ -n "$APPLY" ] && [ "$APPLY" != "--apply" ]; }; then
    echo "usage: bash run_daily.sh <uat|staging|dic_staging|dic_prod> [--apply]"
    exit 1
fi

PY="venv/bin/python -W ignore"
mkdir -p logs
LOG="logs/run_daily_$(date -u +%Y%m%d_%H%M%S).log"
exec > "$LOG" 2>&1

# at the end, whatever the result: move the given files to S3
to_s3() {
    $PY - "$ENVNAME" "$LOG" "$@" <<'PYEOF'
import os
import re
import sys

from export_to_s3 import make_target

env, log, *files = sys.argv[1:]
target = make_target()
for f in [*files, log]:  # this run's log last: it also becomes latest.log
    name = os.path.basename(f)
    y, mo, d = re.search(r"_(\d{4})(\d{2})(\d{2})_", name).groups()
    target.upload(f, "logs", env, f"year={y}", f"month={mo}", f"day={d}", name)
    if f == log:
        target.upload(f, "logs", env, "latest.log")
    os.remove(f)
PYEOF
}

# only one run at a time
exec 9> logs/run_daily.lock
flock -n 9 || { echo "FAILED: another run is still going"; to_s3; exit 1; }

touch logs/.started
finish() {
    local code=$?
    local old new
    old=$(find logs -name 'run_daily_*.log' ! -path "$LOG")                              # left by a failed upload
    new=$(find reports -name 'dl_push_*.json' -newer logs/.started 2>/dev/null)          # this run's push report
    to_s3 $old $new || echo "upload to S3 failed: the files stay in logs/ and reports/"
    exit $code
}
trap finish EXIT

step() {
    local name="$1"; shift
    echo; echo "===== $(date '+%F %T') $name"
    "$@" || { echo; echo "$(date '+%F %T') FAILED at $name - later steps not run"; exit 1; }
}

step "1 export workbench" $PY export_to_s3.py
step "2 map"              $PY dl_workbench_map.py --env "$ENVNAME"
step "3 check"            $PY check_mapping.py --input dl --env "$ENVNAME"
step "4 push $APPLY"      $PY dl_push.py --env "$ENVNAME" $APPLY

echo; echo "$(date '+%F %T') SUCCESS ($ENVNAME ${APPLY:-dry run})"
