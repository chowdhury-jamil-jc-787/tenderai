#!/usr/bin/env bash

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

stage=''
changed=0
stopped=0
old_api=0
old_worker=0

moved=()
installed=()

items=(
  app
  docs
  tests
  .env.example
  .gitignore
  README.md
  requirements.txt
  requirements-dev.txt
  run.py
  setup_env.py
  wsgi.py
  .venv
)

# =============================================
# ERROR HANDLING AND ROLLBACK
# =============================================

finish() {

  local rc=$?

  trap - EXIT
  set +e

  if (( rc != 0 )); then

    echo "Deployment failed: exit code $rc"

    sudo -n "$JOURNALCTL" \
      -u "$API" \
      -u "$WORKER" \
      -n 80 \
      --no-pager || true

    local restore_failed=0

    if (( stopped )); then

      if ! sudo -n "$SYSTEMCTL" stop "$API" "$WORKER"; then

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

        echo "Rollback incomplete. Recovery files: $stage"

        stage=''

      else

        echo "Previous application restored."
        echo "Database migrations have not been reversed."

      fi

    fi

  fi

  [[ -z "$stage" ]] || rm -rf -- "$stage"

  rm -f -- "$ARCHIVE"

  exit "$rc"

}

trap finish EXIT

# =============================================
# SERVER VALIDATION
# =============================================

exec 9>/home/ampecportal/.tender-deploy.lock

flock -n 9 || {
  echo 'Another deployment is already running.'
  exit 1
}

[[ -x "$PYTHON" ]] || {
  echo 'Python 3.11 not found.'
  exit 1
}

[[ -f "$ENV_PATH" && ! -L "$ENV_PATH" && -r "$ENV_PATH" ]] || {
  echo "Missing configuration: $ENV_PATH"
  exit 1
}

[[ $(stat -c '%a' "$ENV_PATH") == 600 ]] || {
  echo 'Production configuration must have mode 600.'
  exit 1
}

[[ ! -e "$APP/.env" && ! -L "$APP/.env" ]] || {
  echo 'Remove .env from the public project directory.'
  exit 1
}

[[ ! -e "$APP/.git" && ! -L "$APP/.git" ]] || {
  echo 'Unexpected Git checkout in deployment directory.'
  exit 1
}

[[ -f /etc/tender-api-bootstrap.ready ]] || {
  echo 'Complete the one-time VPS bootstrap first.'
  exit 1
}

for unit in "$API" "$WORKER"; do
  [[ $($SYSTEMCTL show "$unit" -p LoadState --value) == loaded ]]
done

sudo -n -l "$SYSTEMCTL" stop "$API" "$WORKER" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$API" "$WORKER" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$API" >/dev/null
sudo -n -l "$SYSTEMCTL" start "$WORKER" >/dev/null

# =============================================
# PREPARE APPLICATION
# =============================================

echo "Preparing deployment: $SHA"

stage=$(mktemp -d /home/ampecportal/.tender-deploy.XXXXXXXX)

mkdir "$stage/incoming" "$stage/previous"

tar -xzf "$ARCHIVE" \
  --no-same-owner \
  --no-same-permissions \
  -C "$stage/incoming"

if find "$stage/incoming" -type l -print -quit | grep -q .; then
  echo 'Symbolic links are not allowed.'
  exit 1
fi

for item in "${items[@]}"; do

  [[ "$item" == .venv || -e "$stage/incoming/$item" ]] || {
    echo "Missing application file: $item"
    exit 1
  }

  [[ ! -L "$APP/$item" ]] || {
    echo "Unexpected destination symbolic link: $item"
    exit 1
  }

done

chmod -R go-rwx "$stage/incoming"

# =============================================
# PREPARE PYTHON DEPENDENCIES
# =============================================

"$PYTHON" -m venv "$stage/build-venv"

"$stage/build-venv/bin/python" -m pip wheel \
  --disable-pip-version-check \
  -r "$stage/incoming/requirements.txt" \
  -w "$stage/wheels"

# =============================================
# STOP EXISTING SERVICES
# =============================================

if "$SYSTEMCTL" is-active --quiet "$API"; then
  old_api=1
fi

if "$SYSTEMCTL" is-active --quiet "$WORKER"; then
  old_worker=1
fi

stopped=1

sudo -n "$SYSTEMCTL" stop "$API" "$WORKER"

# =============================================
# DEPLOY DIRECTLY INTO EXISTING DIRECTORY
# =============================================

changed=1

for item in "${items[@]}"; do

  if [[ -e "$APP/$item" ]]; then

    mv -- "$APP/$item" "$stage/previous/$item"

    moved+=("$item")

  fi

  installed+=("$item")

  if [[ "$item" != .venv ]]; then

    mv -- "$stage/incoming/$item" "$APP/$item"

  fi

done

cd "$APP"

"$PYTHON" -m venv .venv

.venv/bin/python -m pip install \
  --disable-pip-version-check \
  --no-index \
  --find-links="$stage/wheels" \
  -r requirements.txt

# =============================================
# DATABASE MIGRATION
# =============================================

export ENV_FILE="$ENV_PATH"
export APP_HOST=127.0.0.1
export APP_PORT="$PORT"
export PYTHONUNBUFFERED=1

echo "Running database migration"

.venv/bin/python -m app.cli init

# =============================================
# START API AND WORKER
# =============================================

echo "Starting API and collection worker"

sudo -n "$SYSTEMCTL" start "$API" "$WORKER"

# =============================================
# APPLICATION HEALTH CHECK
# =============================================

.venv/bin/python - <<'PY'
import time
import httpx

from app.config import settings

cfg = settings()

endpoints = (
    "/api/health",
    "/api/tenders",
    "/api/tenders/review",
    "/api/tenders/rejected",
    "/api/tenders/stats",
    "/api/tenders/filters",
    "/api/worker/status",
) if cfg.legacy_keys_enabled else ("/api/health",)

for attempt in range(12):

    try:

        with httpx.Client(
            base_url=f"http://127.0.0.1:{cfg.port}",
            timeout=12,
            trust_env=False,
            headers={
                "Authorization": f"Bearer {cfg.read_key}"
            },
        ) as client:

            for endpoint in endpoints:

                response = client.get(endpoint)

                response.raise_for_status()

                data = response.json()

                if data.get("status_code") != 200:
                    raise RuntimeError(
                        f"Invalid API response: {endpoint}"
                    )

                if endpoint == "/api/health":
                    if (data.get("result", {}).get("schema") != "ready"
                            or data.get("result", {}).get("api_version") != "2.0.0"):
                        raise RuntimeError("Database not ready")

                if endpoint == "/api/worker/status" and not data.get("result", {}).get("healthy"):
                    raise RuntimeError("Worker heartbeat not ready")
                print(f"PASS: {endpoint}")

            spec = client.get("/api/openapi.json")
            spec.raise_for_status()
            if spec.json().get("info", {}).get("version") != "2.0.0":
                raise RuntimeError("Unexpected OpenAPI version")
            if not cfg.legacy_keys_enabled and client.get("/api/tenders").status_code != 401:
                raise RuntimeError("Legacy API key unexpectedly accepted")

        break

    except (httpx.HTTPError, ValueError, RuntimeError):

        if attempt == 11:
            raise RuntimeError(
                "Local API health check failed"
            ) from None

        time.sleep(5)

print("Local API and database checks passed")

with httpx.Client(
    base_url="https://tenderai.ampecportal.com",
    timeout=20,
    trust_env=False,
    follow_redirects=False,
) as client:

    response = client.get("/api/health")

    response.raise_for_status()

    if (response.json().get("result", {}).get("schema") != "ready"
            or response.json().get("result", {}).get("api_version") != "2.0.0"):
        raise RuntimeError("Public HTTPS health check failed")

    private_paths = (
        "/.env",
        "/app/config.py",
        "/requirements.txt",
        "/.git/config",
        "/.venv/pyvenv.cfg",
    )

    for path in private_paths:

        response = client.get(path)

        if response.status_code not in (403, 404):
            raise RuntimeError(
                f"Private file exposure: {path}"
            )

print("Public HTTPS and security checks passed")
PY

# =============================================
# VERIFY BOTH SERVICES
# =============================================

"$SYSTEMCTL" is-active --quiet "$API"
"$SYSTEMCTL" is-active --quiet "$WORKER"

printf '%s\n' "$SHA" > /home/ampecportal/.tender-deployed-sha

sudo -n "$JOURNALCTL" \
  -u "$API" \
  -u "$WORKER" \
  -n 40 \
  --no-pager || true

echo "======================================="
echo "DEPLOYMENT SUCCESSFUL"
echo "Commit: $SHA"
echo "API: https://tenderai.ampecportal.com"
echo "======================================="

