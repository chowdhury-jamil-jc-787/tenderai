#!/usr/bin/env bash
# Executed as ampecportal through SSH, never as root.
set -Eeuo pipefail
umask 077

APP=/home/ampecportal/tenderai.ampecportal.com
ENV_PATH=/home/ampecportal/.tender-api.env
PYTHON=/opt/alt/python311/bin/python3.11
PORT=18080
SYSTEMCTL=/usr/bin/systemctl
JOURNALCTL=/usr/bin/journalctl
API=tender-api.service
WORKER=tender-worker.service
ARCHIVE=${1:?Archive path required}
SHA=${2:?Commit SHA required}
[[ "$ARCHIVE" =~ ^/home/ampecportal/\.tender-upload-[0-9]+-[0-9]+\.tar\.gz$ ]]
[[ "$SHA" =~ ^[a-f0-9]{40}$ ]]
[[ $(id -un) == ampecportal ]]
[[ -d "$APP" && ! -L "$APP" ]]
[[ -f "$ARCHIVE" && ! -L "$ARCHIVE" ]]

# Keep the one actual app directory. The temporary staging/backup is outside
# the document root and is removed after a successful deploy or rollback.
stage=''
changed=0
stopped=0
old_api=0
old_worker=0
moved=()
installed=()
items=(app docs tests .env.example .gitignore README.md requirements.txt requirements-dev.txt run.py setup_env.py wsgi.py .venv)

finish() {
    local rc=$?
    trap - EXIT
    set +e
    if (( rc != 0 )); then
        echo "Deployment failed (exit $rc); inspecting service logs." >&2
        sudo -n "$JOURNALCTL" -u "$API" -u "$WORKER" -n 80 --no-pager || true
        local restore_failed=0
        if (( stopped )); then
            if ! sudo -n "$SYSTEMCTL" stop "$API" "$WORKER"; then
                echo 'Cannot safely stop services for rollback; preserving backup.' >&2
                restore_failed=1
            else
                if (( changed )); then
                    for item in "${installed[@]}"; do
                        rm -rf -- "$APP/$item" || restore_failed=1
                    done
                    for item in "${moved[@]}"; do
                        mv -- "$stage/previous/$item" "$APP/$item" || restore_failed=1
                    done
                fi
                if (( restore_failed == 0 )); then
                    (( old_api == 0 )) || sudo -n "$SYSTEMCTL" start "$API" || restore_failed=1
                    (( old_worker == 0 )) || sudo -n "$SYSTEMCTL" start "$WORKER" || restore_failed=1
                fi
            fi
            if (( restore_failed )); then
                echo "Rollback incomplete; recovery files retained at $stage" >&2
                stage=''
            else
                echo 'Previous application files restored. Database changes are not reversed.' >&2
            fi
        fi
    fi
    [[ -z "$stage" ]] || rm -rf -- "$stage"
    rm -f -- "$ARCHIVE"
    exit "$rc"
}
trap finish EXIT

# Prevent overlapping deployments even if triggered from another workflow.
exec 9>/home/ampecportal/.tender-deploy.lock
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
[[ -x "$PYTHON" ]] || { echo 'Python 3.11 not found.' >&2; exit 1; }
[[ -f "$ENV_PATH" && ! -L "$ENV_PATH" && -r "$ENV_PATH" ]] || {
    echo "Missing protected production configuration: $ENV_PATH" >&2; exit 1;
}
[[ $(stat -c '%a' "$ENV_PATH") == 600 ]] || { echo 'Production env must have mode 600.' >&2; exit 1; }
[[ ! -e "$APP/.env" && ! -L "$APP/.env" ]] || { echo 'Remove .env from public project directory.' >&2; exit 1; }
[[ ! -e "$APP/.git" && ! -L "$APP/.git" ]] || { echo 'Expected archive deployment, not a server Git checkout.' >&2; exit 1; }
# Bootstrap marker is root-owned; it confirms services and the proxy were provisioned.
[[ -f /etc/tender-api-bootstrap.ready ]] || { echo 'Run the one-time VPS bootstrap first.' >&2; exit 1; }
for unit in "$API" "$WORKER"; do
    [[ $($SYSTEMCTL show "$unit" -p LoadState --value) == loaded ]]
done
# Check exact sudo permissions before taking down any existing services.
sudo -n -l "$SYSTEMCTL" stop "$API" "$WORKER" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$API" "$WORKER" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$API" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$WORKER" >/dev/null

stage=$(mktemp -d /home/ampecportal/.tender-deploy.XXXXXXXX)
mkdir "$stage/incoming" "$stage/previous"
tar -xzf "$ARCHIVE" --no-same-owner --no-same-permissions -C "$stage/incoming"
if find "$stage/incoming" -type l -print -quit | grep -q .; then
    echo 'Symlinked source files are not allowed in a deployment.' >&2; exit 1
fi
for item in "${items[@]}"; do
    [[ "$item" == .venv || -e "$stage/incoming/$item" ]] || { echo "Missing $item" >&2; exit 1; }
    [[ ! -L "$APP/$item" ]] || { echo "Unexpected destination symlink: $item" >&2; exit 1; }
done
# Private files remain unreadable by the Apache static-file user even if
# the reverse proxy is accidentally bypassed.
chmod -R go-rwx "$stage/incoming"

# Download/build dependency wheels before stopping the live processes.
"$PYTHON" -m venv "$stage/build-venv"
"$stage/build-venv/bin/python" -m pip wheel --disable-pip-version-check \
    -r "$stage/incoming/requirements.txt" -w "$stage/wheels"

if "$SYSTEMCTL" is-active --quiet "$API"; then old_api=1; fi
if "$SYSTEMCTL" is-active --quiet "$WORKER"; then old_worker=1; fi
stopped=1
sudo -n "$SYSTEMCTL" stop "$API" "$WORKER"
changed=1
for item in "${items[@]}"; do
    if [[ -e "$APP/$item" ]]; then
        mv -- "$APP/$item" "$stage/previous/$item"
        moved+=("$item")
    fi
    # Record the destination before installing so a partial operation is cleaned up.
    installed+=("$item")
    if [[ "$item" != .venv ]]; then
        mv -- "$stage/incoming/$item" "$APP/$item"
    fi
done
cd "$APP"
"$PYTHON" -m venv .venv
.venv/bin/python -m pip install --disable-pip-version-check --no-index \
    --find-links="$stage/wheels" -r requirements.txt
export ENV_FILE="$ENV_PATH" APP_HOST=127.0.0.1 APP_PORT="$PORT"
export PYTHONUNBUFFERED=1
.venv/bin/python -m app.cli init
sudo -n "$SYSTEMCTL" start "$API" "$WORKER"

# Verify actual HTTP JSON, including authenticated endpoints, without exposing keys.
.venv/bin/python - <<'PY'
import time
import httpx
from app.config import settings

cfg = settings()
checks = ("/api/health", "/api/tenders", "/api/tenders/review", "/api/tenders/rejected", "/api/tenders/stats")
for attempt in range(12):
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{cfg.port}", timeout=12, trust_env=False,
                          headers={"Authorization": f"Bearer {cfg.read_key}"}) as client:
            for path in checks:
                response = client.get(path)
                response.raise_for_status()
                data = response.json()
                if data.get("status_code") != 200:
                    raise RuntimeError(f"Invalid envelope: {path}")
                if path == "/api/health" and data.get("result", {}).get("schema") != "ready":
                    raise RuntimeError("Database not ready")
        break
    except (httpx.HTTPError, ValueError, RuntimeError):
        if attempt == 11:
            raise RuntimeError("Local API readiness checks failed") from None
        time.sleep(5)
print("Local API, authentication and database: OK")

# External domain must be routed to the application with valid TLS.
with httpx.Client(base_url="https://tenderai.ampecportal.com", timeout=20, trust_env=False,
                  follow_redirects=False) as client:
    response = client.get("/api/health")
    response.raise_for_status()
    if response.json().get("result", {}).get("schema") != "ready":
        raise RuntimeError("Public HTTPS health check failed")
    for path in ("/.env", "/app/config.py", "/requirements.txt", "/.git/config", "/.venv/pyvenv.cfg"):
        response = client.get(path)
        if response.status_code not in (403, 404):
            raise RuntimeError(f"Unexpected public file response: {path} ({response.status_code})")
print("Public HTTPS and private file checks: OK")
PY
"$SYSTEMCTL" is-active --quiet "$API"
"$SYSTEMCTL" is-active --quiet "$WORKER"
# Persist successful commit marker outside the document root.
printf '%s\n' "$SHA" > /home/ampecportal/.tender-deployed-sha
sudo -n "$JOURNALCTL" -u "$API" -u "$WORKER" -n 40 --no-pager || true
echo "Deployment successful: $SHA"
