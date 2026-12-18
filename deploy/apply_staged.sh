#!/usr/bin/env bash
# Apply the deploy that deploy/deploy.sh queued for tonight (~/freshjobs-staged), from the nightly timer
# freshjobs-nightly-deploy (after the 09:15 UTC backup). Every backend restart empties the database cache, so pages
# load slowly until it fills again (15 restarts in one day, 2026-12-17): changes that need a restart are grouped
# here into one restart a night, at the quietest hour.
#
# The staged folder holds code.tgz (repo files), gone.txt (deleted files), scope (backend|polling|discovery), head
# (the commit), optionally frontend.tgz (a built dist) and pre_restart.sh (run with the backend and every other
# database writer stopped and the maintenance page up, e.g. a database migration; a failure there leaves the old
# code and database running and keeps the staged deploy for a look).
set -euo pipefail
STAGED=~/freshjobs-staged
LOG=~/freshjobs-data/nightly-deploy.log
exec >>"$LOG" 2>&1
echo "== $(date -u +%FT%TZ) nightly deploy"
if [ ! -f "$STAGED/head" ]; then echo "nothing staged"; exit 0; fi
SCOPE=$(cat "$STAGED/scope")
HEAD=$(cat "$STAGED/head")
POLL_LANES="fast hr slow workday bulk"
DIST=~/freshjobs/frontend/dist

stopped_units=()
# Whatever happens below, the site comes back: the backend, the stopped units and the health timer are started
# and the maintenance page removed on the way out (a no-op when all is running).
cleanup() {
  systemctl is-active -q freshjobs-backend || sudo systemctl start freshjobs-backend || true
  for u in "${stopped_units[@]}"; do systemctl is-active -q "$u" || sudo systemctl start "$u" || true; done
  sudo systemctl start freshjobs-health.timer || true
  rm -f ~/freshjobs/frontend/dist/maintenance.json ~/freshjobs/frontend/dist.prev/maintenance.json
}
trap cleanup EXIT
if [ -f "$STAGED/pre_restart.sh" ]; then
  # The backup of the night must be finished first (the migration's only way back).
  for _ in $(seq 60); do
    if find ~/freshjobs-data/backups -name "jobs-$(date -u +%Y%m%d).db.gz" -mmin +2 | grep -q . \
       && ! pgrep -f "freshjobs-backup$" >/dev/null; then break; fi
    sleep 60
  done
  echo "{\"message\": \"FreshJobs is being upgraded to load pages faster.\", \"until\": \"$(date -u -d '+90 min' +%FT%TZ)\"}" \
    > "$DIST/maintenance.json"
  sudo systemctl stop freshjobs-health.timer
  for u in $(systemctl list-units --type=service --state=running 'freshjobs-*' --no-legend | awk '{print $1}'); do
    case "$u" in freshjobs-backend.service|freshjobs-nightly-deploy.service) ;; *) sudo systemctl stop "$u"; stopped_units+=("$u") ;; esac
  done
  sudo systemctl stop freshjobs-backend
  pkill -f "app.pipeline.scoring$" || true  # the scoring process outlives the backend
  sleep 5
  echo "stopped: backend ${stopped_units[*]:-}"
  if ! bash "$STAGED/pre_restart.sh"; then
    echo "pre_restart.sh FAILED: starting the old code again; the staged deploy is kept"
    sudo systemctl start freshjobs-backend
    for u in "${stopped_units[@]}"; do sudo systemctl start "$u" || true; done
    sudo systemctl start freshjobs-health.timer
    rm -f "$DIST/maintenance.json"
    exit 1
  fi
fi

tar -xzf "$STAGED/code.tgz" -C ~/freshjobs
if [ -s "$STAGED/gone.txt" ]; then (cd ~/freshjobs && while read -r f; do rm -f -- "$f"; done < "$STAGED/gone.txt"); fi
if [ -f "$STAGED/frontend.tgz" ]; then
  (cd ~/freshjobs/frontend && rm -rf dist.new && mkdir dist.new && tar -xzf "$STAGED/frontend.tgz" -C dist.new --strip-components=1 \
    && rm -rf dist.prev && mv dist dist.prev && mv dist.new dist)
  DIST=~/freshjobs/frontend/dist
fi
if [ -f "$STAGED/reqs" ]; then ~/freshjobs/backend/.venv/bin/pip install -q -r ~/freshjobs/backend/requirements.txt; fi

if ! cmp -s ~/freshjobs/deploy/freshjobs-backend.service /etc/systemd/system/freshjobs-backend.service; then
  sudo cp ~/freshjobs/deploy/freshjobs-backend.service /etc/systemd/system/ && sudo systemctl daemon-reload
  [ "$SCOPE" = backend ] || SCOPE=backend  # a changed unit takes effect only with a restart
  echo "installed the changed backend unit"
fi

restart_lane() {
  pid=$(pgrep -f "app.lanes $1\$" | head -1 || true)
  if [ -n "$pid" ]; then kill "$pid"; echo "restarted the $1 worker"; fi
}
if [ -f "$STAGED/pre_restart.sh" ]; then
  sudo systemctl start freshjobs-backend
  for u in "${stopped_units[@]}"; do sudo systemctl start "$u" || true; done
  sudo systemctl start freshjobs-health.timer
  rm -f ~/freshjobs/frontend/dist/maintenance.json ~/freshjobs/frontend/dist.prev/maintenance.json
  echo "started the backend and ${stopped_units[*]:-no other units}"
else
  case "$SCOPE" in
    backend) sudo systemctl restart freshjobs-backend; echo "restarted the backend" ;;
    polling) for lane in $POLL_LANES; do restart_lane "$lane"; done ;;
    discovery) restart_lane discovery ;;
  esac
fi
echo "$HEAD" > ~/freshjobs/.deployed
rm -rf "$STAGED.done" && mv "$STAGED" "$STAGED.done"
echo "deployed $HEAD ($SCOPE)"
