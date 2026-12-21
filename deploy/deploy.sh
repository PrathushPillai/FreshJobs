#!/usr/bin/env bash
# Send the committed code to the server and restart only what the change needs. Run from the repo root on the laptop
# (Git Bash), after the tests and the build passed:
#   FRESHJOBS_HOST=ubuntu@<server ip> deploy/deploy.sh            # what changed since the last deploy
#   FRESHJOBS_HOST=ubuntu@<server ip> deploy/deploy.sh --full     # everything, and a full restart
#   FRESHJOBS_HOST=ubuntu@<server ip> deploy/deploy.sh --now      # restart now instead of tonight
#
# A change that needs a restart is queued for tonight (2026-12-17: 15 restarts in a day, each leaving pages slow
# until the cache filled): the files, the scope and a built frontend go to ~/freshjobs-staged, and the timer
# freshjobs-nightly-deploy applies them at 09:40 UTC (deploy/apply_staged.sh). A later deploy the same day replaces
# the queue with everything since the live commit. Changes needing no restart still go live at once, unless a queued
# deploy is waiting (then they join it, so nothing goes live out of order). PRE_RESTART=<file> adds a step run with
# the backend stopped (a database migration).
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
# Through Google's IAP tunnel (an ~/.ssh/config alias whose ProxyCommand is gcloud), Git Bash's own ssh hangs on
# piped data, so Windows' OpenSSH carries it (FRESHJOBS_SSH overrides either way).
SSH_BIN="${FRESHJOBS_SSH:-ssh}"
case "$HOST" in *-iap) [ -z "${FRESHJOBS_SSH:-}" ] && [ -x /c/Windows/System32/OpenSSH/ssh.exe ] && SSH_BIN=/c/Windows/System32/OpenSSH/ssh.exe ;; esac
SSH="$SSH_BIN -i $KEY -o StrictHostKeyChecking=accept-new"
# No input for the remote commands that read none: through the IAP tunnel such an ssh waited on the caller's input
# and the deploy hung on its first command (2026-12-20). Commands that send data pipe or redirect their own.
exec </dev/null
FULL=false
NOW=false
for arg in "$@"; do
  case "$arg" in --full) FULL=true ;; --now) NOW=true ;; *) echo "unknown option $arg" >&2; exit 1 ;; esac
done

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

# Rule check (2026-12-20): a change to the job rules (IT label, US place, visa wording, years, pay, scam flags) is run
# over the same ~12,000 live jobs with the deployed code and the new code first, and every job whose label changes is
# listed with examples. Rule fixes kept bringing side effects found days later in the feed; a big change to the IT
# label or the US place stops the deploy until the examples were read: then RULES_REVIEWED=1 deploy.sh ...
RULE_RE='^backend/app/pipeline/(tech_roles|filters|locations|sponsorship|normalize|pay|listing_quality)\.py$'
if echo "$CHANGED" | grep -Eq "$RULE_RE" && [ "${RULES_REVIEWED:-}" != 1 ]; then
  echo "== rule check: the new rules over live jobs (a few minutes)"
  git -c core.autocrlf=false archive --format=tar "$HEAD" -- backend/app backend/scripts/rule_snapshot.py | gzip \
    | $SSH "$HOST" 'rm -rf ~/rulecheck/new && mkdir -p ~/rulecheck/new && tar -xzf - -C ~/rulecheck/new'
  set +e
  $SSH "$HOST" 'set -e; cd ~/freshjobs/backend
    export RULECHECK_DB=$(PYTHONPATH=. .venv/bin/python -c "from app.config import settings; print(settings.database_url.split(\"///\")[-1])")
    S=~/rulecheck/new/backend/scripts/rule_snapshot.py; IDS=~/rulecheck/ids-$(date +%F).json; OLD=~/rulecheck/old-$(cat ~/freshjobs/.deployed).json
    [ -f "$IDS" ] || PYTHONPATH=. nice .venv/bin/python "$S" ids "$IDS"
    { [ -f "$OLD" ] && [ "$OLD" -nt "$IDS" ]; } || PYTHONPATH=. nice .venv/bin/python "$S" snap "$IDS" "$OLD"
    PYTHONPATH=~/rulecheck/new/backend nice .venv/bin/python "$S" snap "$IDS" ~/rulecheck/new.json
    find ~/rulecheck -name "*.json" -mtime +3 -delete
    .venv/bin/python "$S" diff "$OLD" ~/rulecheck/new.json'
  rc=$?
  set -e
  if [ "$rc" = 3 ]; then
    echo "!! stopped: read the rule check above. If every change is right: RULES_REVIEWED=1 deploy/deploy.sh ..." >&2
    exit 1
  fi
  [ "$rc" = 0 ] || { echo "!! the rule check failed (exit $rc)" >&2; exit 1; }
fi

QUEUED=$($SSH "$HOST" 'cat ~/freshjobs-staged/head 2>/dev/null || true')
if ! $NOW && { [ "$scope" != none ] || [ -n "$QUEUED" ] || [ -n "${PRE_RESTART:-}" ]; }; then
  [ "$scope" = none ] && scope=$($SSH "$HOST" 'cat ~/freshjobs-staged/scope 2>/dev/null || echo backend')
  [ -n "${PRE_RESTART:-}" ] && scope=backend
  echo "== queueing $(echo "$EXISTING" | grep -c . || true) changed files for tonight's deploy ($scope restart)"
  $SSH "$HOST" 'rm -rf ~/freshjobs-staged && mkdir -p ~/freshjobs-staged'
  # shellcheck disable=SC2086
  git -c core.autocrlf=false archive --format=tar "$HEAD" -- $EXISTING | gzip | $SSH "$HOST" 'cat > ~/freshjobs-staged/code.tgz'
  echo "$GONE" | $SSH "$HOST" 'cat > ~/freshjobs-staged/gone.txt'
  if echo "$CHANGED" | grep -q '^frontend/'; then
    echo "== building the frontend"
    (cd frontend && npm run build >/dev/null)
    tar -czf - -C frontend dist | $SSH "$HOST" 'cat > ~/freshjobs-staged/frontend.tgz'
  fi
  [ -n "${PRE_RESTART:-}" ] && $SSH "$HOST" 'cat > ~/freshjobs-staged/pre_restart.sh' < "$PRE_RESTART"
  echo "$CHANGED" | grep -q '^backend/requirements.txt$' && $SSH "$HOST" 'touch ~/freshjobs-staged/reqs'
  # The nightly step itself (deploy/ files restart nothing) goes in at once, then the queue is marked ready.
  git -c core.autocrlf=false archive --format=tar "$HEAD" -- deploy | gzip | $SSH "$HOST" "set -e
    tar -xzf - -C ~/freshjobs
    sudo cp ~/freshjobs/deploy/freshjobs-nightly-deploy.service ~/freshjobs/deploy/freshjobs-nightly-deploy.timer /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now freshjobs-nightly-deploy.timer >/dev/null
    echo $scope > ~/freshjobs-staged/scope && echo $HEAD > ~/freshjobs-staged/head"
  echo "queued: goes live at 09:40 UTC; log ~/freshjobs-data/nightly-deploy.log (run now: deploy.sh --now)"
  exit 0
fi
$NOW && [ -n "$QUEUED" ] && $SSH "$HOST" 'rm -rf ~/freshjobs-staged' && echo "== the queued deploy is replaced by this one"

if echo "$CHANGED" | grep -q '^frontend/'; then
  # Known vulnerabilities in the packages the site ships (a warning: the deploy goes on).
  (cd frontend && npm audit --omit=dev --audit-level=high >/dev/null 2>&1) || echo "!! npm audit reports a high or critical vulnerability: run 'npm audit' in frontend/"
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
sudo install -m 755 ~/freshjobs/deploy/freshjobs-audit.sh /usr/local/bin/freshjobs-audit
sudo cp ~/freshjobs/deploy/freshjobs-health.service ~/freshjobs/deploy/freshjobs-health.timer \
  ~/freshjobs/deploy/freshjobs-audit.service ~/freshjobs/deploy/freshjobs-audit.timer /etc/systemd/system/
# A changed backend unit (UMask, environment) is installed here too; it takes effect with the next backend restart.
if ! cmp -s ~/freshjobs/deploy/freshjobs-backend.service /etc/systemd/system/freshjobs-backend.service; then
  sudo cp ~/freshjobs/deploy/freshjobs-backend.service /etc/systemd/system/
  echo "installed the changed backend unit"
fi
sudo systemctl daemon-reload
sudo systemctl enable --now freshjobs-health.timer freshjobs-audit.timer >/dev/null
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

# Screen check: a headless browser logs in as the portal-check account and opens every screen,
# desktop and phone width (backend/scripts/ui_check.py). Runs on this machine (it needs Chrome).
if [ "${SKIP_UI_CHECK:-0}" != "1" ] && { [ "$scope" = "backend" ] || echo "$CHANGED" | grep -q '^frontend/'; }; then
  SITE=$($SSH "$HOST" "grep -m1 '^PUBLIC_URL=' ~/freshjobs/.env | cut -d= -f2-" | tr -d '\r"')
  CA=$($SSH "$HOST" 'cat ~/freshjobs-data/check_account.json')
  PY=backend/.venv/Scripts/python.exe; [ -x "$PY" ] || PY=backend/.venv/bin/python
  echo "== screen check (waits for the site to answer)"
  for _ in $(seq 60); do curl -fsS -o /dev/null "$SITE/api/status" && break; sleep 5; done
  sleep 60  # let the first polls' catch-up and the first-page warm-up settle: a cold first minute is not what users see
  FRESHJOBS_CHECK_EMAIL=$(printf '%s' "$CA" | "$PY" -c "import json,sys;print(json.load(sys.stdin)['email'])") \
  FRESHJOBS_CHECK_PASSWORD=$(printf '%s' "$CA" | "$PY" -c "import json,sys;print(json.load(sys.stdin)['password'])") \
    "$PY" backend/scripts/ui_check.py --base "$SITE" || echo "!! the screen check found problems (above): look before leaving it live"
  unset CA
fi
