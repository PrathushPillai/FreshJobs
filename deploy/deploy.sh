#!/usr/bin/env bash
# Send the committed code to the server and restart only what the change needs. Run from the repo root on the laptop
# (Git Bash), after the tests and the build passed:
#   FRESHJOBS_HOST=ubuntu@<server ip> deploy/deploy.sh            # what changed since the last deploy
#   FRESHJOBS_HOST=ubuntu@<server ip> deploy/deploy.sh --full     # everything, and a full restart
#
# Every backend restart left the next visitor on a cold database and cut the slow lane's pass short (91 restarts in a
# week, 2026-12-16), so (2026-12-16):
#  - only files changed since the deployed commit (~/freshjobs/.deployed on the server) are sent; HEAD must be
#    committed;
#  - a frontend change is built here and swapped in (the old build kept as dist.prev): no restart;
#  - tests, scripts and app/health.py (its own process on a timer): no restart;
#  - discovery-only modules (DISCOVERY_ONLY): only the discovery worker is restarted;
#  - adapters in app/sources (not http_util, which the API uses too): only the polling workers;
#  - anything else in the backend, or requirements.txt: the whole backend (the workers with it);
#  - the backup script and the health timer are installed; a Caddyfile change is only reported (it needs the domain).
# A worker is restarted by ending its process: the backend's supervisor starts it again within seconds.
set -euo pipefail
HOST="${FRESHJOBS_HOST:?set FRESHJOBS_HOST=ubuntu@<server ip>}"
KEY="${FRESHJOBS_KEY:-$HOME/.ssh/freshjobs_oracle}"
SSH="ssh -i $KEY -o StrictHostKeyChecking=accept-new"
FULL=false
[ "${1:-}" = "--full" ] && FULL=true

DISCOVERY_ONLY="upkeep autodiscover bulk_discovery board_lists copy_boards board_review coverage prune phenom_rollout
icims_jibe sbir product_lists source_names blasting unseen"
POLL_LANES="fast hr slow workday bulk"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "commit first: deploy sends the committed code only" >&2
  exit 1
fi
HEAD=$(git rev-parse HEAD)
DEPLOYED=$($SSH "$HOST" 'cat ~/freshjobs/.deployed 2>/dev/null || true')
if ! $FULL && [ -z "$DEPLOYED" ]; then
  echo "no deployed commit recorded on the server: run with --full once" >&2
  exit 1
fi
$FULL && CHANGED=$(git ls-files) || CHANGED=$(git diff --name-only "$DEPLOYED" "$HEAD")
if [ -z "$CHANGED" ]; then
  echo "nothing changed since $DEPLOYED"
  exit 0
fi
EXISTING=$(echo "$CHANGED" | while read -r f; do [ -e "$f" ] && echo "$f"; done)
GONE=$(echo "$CHANGED" | while read -r f; do [ -e "$f" ] || echo "$f"; done)

# What to restart: none < discovery < polling < backend
scope=none
for f in $CHANGED; do
  case "$f" in
    backend/tests/*|backend/scripts/*|*.md|frontend/*|deploy/*|.github/*) ;;
    backend/app/health.py) ;;  # the health check runs as its own process every 15 minutes
    backend/requirements.txt) scope=backend ;;
    backend/app/pipeline/*.py)
      m=$(basename "$f" .py)
      if echo " $DISCOVERY_ONLY " | tr '\n' ' ' | grep -q " $m "; then
        [ "$scope" = none ] && scope=discovery
      else scope=backend; fi ;;
    backend/app/sources/http_util.py) scope=backend ;;
    backend/app/sources/*)
      [ "$scope" = none ] || [ "$scope" = discovery ] && scope=polling ;;
    backend/*) scope=backend ;;
  esac
done
$FULL && scope=backend
if [ "$scope" = polling ] && echo "$CHANGED" | grep -q '^backend/app/pipeline/'; then scope=backend; fi

if echo "$CHANGED" | grep -q '^frontend/'; then
  echo "== building the frontend"
  (cd frontend && npm run build >/dev/null)
  tar -czf - -C frontend dist | $SSH "$HOST" 'set -e; cd ~/freshjobs/frontend
    rm -rf dist.new && mkdir dist.new && tar -xzf - -C dist.new --strip-components=1
    rm -rf dist.prev; [ -d dist ] && mv dist dist.prev; mv dist.new dist'
fi

echo "== sending $(echo "$EXISTING" | grep -c . || true) changed files"
if [ -n "$EXISTING" ]; then
  # shellcheck disable=SC2086
  git -c core.autocrlf=false archive --format=tar "$HEAD" -- $EXISTING | gzip | $SSH "$HOST" 'mkdir -p ~/freshjobs && tar -xzf - -C ~/freshjobs'
fi
if [ -n "$GONE" ]; then
  echo "$GONE" | $SSH "$HOST" 'cd ~/freshjobs && while read -r f; do rm -f -- "$f"; done'
fi

echo "== on the server: $scope restart"
$SSH "$HOST" "SCOPE=$scope POLL_LANES='$POLL_LANES' HEAD=$HEAD REQS=$(echo "$CHANGED" | grep -c '^backend/requirements.txt$' || true) bash -s" <<'REMOTE'
set -e
# git archive (with core.autocrlf off) sends the files as the repository stores them: Unix line endings.
cd ~/freshjobs/backend
[ -d .venv ] || python3 -m venv .venv
if [ "$REQS" != "0" ]; then .venv/bin/pip install -q -r requirements.txt; fi
sudo install -m 755 ~/freshjobs/deploy/freshjobs-backup.sh /usr/local/bin/freshjobs-backup
sudo cp ~/freshjobs/deploy/freshjobs-health.service ~/freshjobs/deploy/freshjobs-health.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now freshjobs-health.timer >/dev/null
restart_lane() {
  # The pattern is anchored at the end, so it never matches this shell's own command line.
  pid=$(pgrep -f "app.lanes $1\$" | head -1 || true)
  if [ -n "$pid" ]; then kill "$pid"; echo "restarted the $1 worker"; fi
}
case "$SCOPE" in
  backend) sudo systemctl restart freshjobs-backend; echo "restarted the backend (it reads its first pages ahead)" ;;
  polling) for lane in $POLL_LANES; do restart_lane "$lane"; done ;;
  discovery) restart_lane discovery ;;
  *) echo "nothing to restart" ;;
esac
echo "$HEAD" > ~/freshjobs/.deployed
REMOTE
if git diff --name-only "${DEPLOYED:-$HEAD}" "$HEAD" | grep -q '^deploy/Caddyfile$'; then
  echo "note: deploy/Caddyfile changed: install it by hand (replace {{DOMAIN}}, caddy validate, reload)"
fi
