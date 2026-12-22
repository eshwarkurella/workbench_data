#!/usr/bin/env bash
# Daily DL dump -> DHMS database. The steps run in order; when one fails, the rest (so also the push) does not run.
#   bash run_daily.sh dic_prod            # export, map, check, dry run: nothing written to the DHMS database
#   bash run_daily.sh dic_prod --apply    # the same, then the push is committed
# Log: logs/run_daily_<time>.log (kept 30 days). Last line: SUCCESS, or FAILED at <step>. Exit code 1 on failure.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

ENVNAME="${1:-}"
APPLY="${2:-}"
if [ -z "$ENVNAME" ] || { [ -n "$APPLY" ] && [ "$APPLY" != "--apply" ]; }; then
    echo "usage: bash run_daily.sh <uat|staging|dic_staging|dic_prod> [--apply]"
    exit 1
fi

mkdir -p logs
find logs -name 'run_daily_*.log' -mtime +30 -delete
exec > "logs/run_daily_$(date +%Y%m%d_%H%M%S).log" 2>&1

# only one run at a time
exec 9> logs/run_daily.lock
flock -n 9 || { echo "FAILED: another run is still going"; exit 1; }

PY="venv/bin/python -W ignore"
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
