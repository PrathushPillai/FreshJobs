#!/usr/bin/env bash
# Weekly: are any of the backend's installed Python packages known to be vulnerable? pip-audit (in its own venv,
# so it never touches the app's) checks the exact versions installed against PyPI's advisory database and writes
# ~/freshjobs-data/pip-audit.json, which the health check reads ("package audit"). Installed by deploy.sh.
set -uo pipefail
umask 077
DATA=/home/ubuntu/freshjobs-data
VENV=/home/ubuntu/audit-venv
[ -x "$VENV/bin/pip-audit" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -U pip-audit || { echo "could not install pip-audit"; exit 1; }
REQ=$(mktemp)
trap 'rm -f "$REQ" "$DATA/pip-audit.part.json"' EXIT
/home/ubuntu/freshjobs/backend/.venv/bin/pip freeze --exclude-editable > "$REQ"
# Exit code 1 means "vulnerabilities found" (the report is still written); anything else is a failed run.
"$VENV/bin/pip-audit" -r "$REQ" --no-deps --disable-pip --progress-spinner off -f json -o "$DATA/pip-audit.part.json"
rc=$?
if [ "$rc" -le 1 ] && [ -s "$DATA/pip-audit.part.json" ]; then
  mv "$DATA/pip-audit.part.json" "$DATA/pip-audit.json"
  rm -f "$DATA/pip-audit.err"
else
  echo "pip-audit failed with exit code $rc at $(date -u +%FT%TZ)" > "$DATA/pip-audit.err"
fi
exit 0
