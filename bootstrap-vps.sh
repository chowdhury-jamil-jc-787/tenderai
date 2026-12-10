#!/usr/bin/env bash
# One-time administrator setup. Review before running as root.
# The account must not be given unrestricted passwordless sudo.
set -Eeuo pipefail
umask 022
[[ $EUID == 0 ]] || { echo 'Run as root via sudo.' >&2; exit 1; }
USER_NAME=ampecportal
GROUP_NAME=$(id -gn "$USER_NAME")
APP=/home/ampecportal/tenderai.ampecportal.com
PYTHON=/opt/alt/python311/bin/python3.11
ENV_PATH=/home/ampecportal/.tender-api.env
DOMAIN=tenderai.ampecportal.com
PORT=18080
[[ -d "$APP" && ! -L "$APP" && -x "$PYTHON" ]]
[[ -f "$ENV_PATH" && ! -L "$ENV_PATH" ]]
[[ $(stat -c '%U:%a' "$ENV_PATH") == "$USER_NAME:600" ]] || {
    echo 'Production env must be owned by ampecportal, mode 600.' >&2; exit 1;
}
[[ ! -e "$APP/.env" && ! -e "$APP/.git" ]] || { echo 'Remove private files from document root.' >&2; exit 1; }
[[ ! -e /etc/tender-api-bootstrap.ready ]] || { echo 'Already bootstrapped; review existing configuration.' >&2; exit 1; }
# Never overwrite existing services or domain include files silently.
for file in /etc/systemd/system/tender-api.service /etc/systemd/system/tender-worker.service /etc/sudoers.d/tec-tender-deploy; do
    [[ ! -e "$file" ]] || { echo "Already exists: $file" >&2; exit 1; }
done
for protocol in std ssl; do
    file="/etc/apache2/conf.d/userdata/$protocol/2_4/$USER_NAME/$DOMAIN/tec-tender-proxy.conf"
    [[ ! -e "$file" ]] || { echo "Already exists: $file" >&2; exit 1; }
done
command -v flock >/dev/null
command -v visudo >/dev/null
[[ -x /usr/local/cpanel/scripts/rebuildhttpdconf ]]
[[ -x /usr/local/cpanel/scripts/restartsrv_httpd ]]
APACHE=$(command -v apachectl)
"$APACHE" -t
modules=$("$APACHE" -M 2>&1)
for module in proxy_module proxy_http_module rewrite_module; do
    grep -q "$module" <<< "$modules" || { echo "Missing Apache module: $module" >&2; exit 1; }
done
if ss -H -ltn "sport = :$PORT" | grep -q .; then
    echo "Port $PORT is already in use; choose a free port before proceeding." >&2; exit 1
fi
# Roll back only the dedicated files that this bootstrap is about to create.
# Existing paths were checked above. Never touch other domains or services.
sudoers_tmp=''
configured_apache=0
completed=0
cleanup_bootstrap() {
    local rc=$?
    trap - EXIT
    set +e
    [[ -z "$sudoers_tmp" ]] || rm -f -- "$sudoers_tmp"
    if (( rc != 0 && completed == 0 )); then
        echo 'Bootstrap failed; removing dedicated setup files.' >&2
        systemctl disable tender-api.service tender-worker.service >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/tender-api.service /etc/systemd/system/tender-worker.service /etc/sudoers.d/tec-tender-deploy
        for protocol in std ssl; do
            rm -f "/etc/apache2/conf.d/userdata/$protocol/2_4/$USER_NAME/$DOMAIN/tec-tender-proxy.conf"
        done
        systemctl daemon-reload || true
        if (( configured_apache )); then
            /usr/local/cpanel/scripts/rebuildhttpdconf && "$APACHE" -t && /usr/local/cpanel/scripts/restartsrv_httpd || echo 'Administrator must inspect Apache recovery.' >&2
        fi
    fi
    exit "$rc"
}
trap cleanup_bootstrap EXIT
# Set up two root-managed units. They execute only as the cPanel account.
for service in api worker; do
    if [[ "$service" == api ]]; then subcommand=serve; else subcommand=worker; fi
    cat > "/etc/systemd/system/tender-$service.service" <<UNIT
[Unit]
Description=TEC Tender $service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
Group=$GROUP_NAME
WorkingDirectory=$APP
Environment=ENV_FILE=$ENV_PATH
Environment=APP_HOST=127.0.0.1
Environment=APP_PORT=$PORT
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP/.venv/bin/python -m app.cli $subcommand
Restart=always
RestartSec=10
TimeoutStopSec=45
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
    chmod 644 "/etc/systemd/system/tender-$service.service"
done
# Exact command arguments: no general systemctl, shell or sudo rights.
sudoers_tmp=$(mktemp)
cat > "$sudoers_tmp" <<'SUDO'
ampecportal ALL=(root) NOPASSWD: /usr/bin/systemctl stop tender-api.service tender-worker.service, /usr/bin/systemctl start tender-api.service tender-worker.service, /usr/bin/systemctl start tender-api.service, /usr/bin/systemctl start tender-worker.service, /usr/bin/journalctl -u tender-api.service -u tender-worker.service -n 80 --no-pager, /usr/bin/journalctl -u tender-api.service -u tender-worker.service -n 40 --no-pager
SUDO
visudo -cf "$sudoers_tmp"
install -o root -g root -m 0440 "$sudoers_tmp" /etc/sudoers.d/tec-tender-deploy
visudo -c

# Domain-specific cPanel Apache includes. Do not edit generated httpd.conf.
# The requested app path is the document root, so explicitly deny static files.
# Keep certificate-validation paths accessible for cPanel AutoSSL.
for protocol in std ssl; do
    dir="/etc/apache2/conf.d/userdata/$protocol/2_4/$USER_NAME/$DOMAIN"
    mkdir -p "$dir"
    cat > "$dir/tec-tender-proxy.conf" <<APACHE_CONF
<Directory "$APP">
    Options -Indexes
    AllowOverride None
    Require all denied
</Directory>
<Directory "$APP/.well-known/acme-challenge">
    Require all granted
</Directory>
<Directory "$APP/.well-known/pki-validation">
    Require all granted
</Directory>
APACHE_CONF
    if [[ "$protocol" == ssl ]]; then
        cat >> "$dir/tec-tender-proxy.conf" <<APACHE_CONF
ProxyRequests Off
ProxyPreserveHost On
ProxyPass "/.well-known/acme-challenge/" "!"
ProxyPass "/.well-known/pki-validation/" "!"
ProxyPass "/" "http://127.0.0.1:$PORT/" connectiontimeout=5 timeout=240
ProxyPassReverse "/" "http://127.0.0.1:$PORT/"
APACHE_CONF
    else
        cat >> "$dir/tec-tender-proxy.conf" <<'APACHE_CONF'
RewriteEngine On
RewriteCond %{REQUEST_URI} !^/\.well-known/(acme-challenge|pki-validation)/
RewriteRule ^ https://tenderai.ampecportal.com%{REQUEST_URI} [R=301,L,NE]
APACHE_CONF
    fi
    chmod 644 "$dir/tec-tender-proxy.conf"
done
configured_apache=1
/usr/local/cpanel/scripts/rebuildhttpdconf
"$APACHE" -t
/usr/local/cpanel/scripts/restartsrv_httpd
systemctl daemon-reload
systemctl enable tender-api.service tender-worker.service
# Do not start empty services; the first GitHub deployment installs their code.
install -o root -g root -m 0644 /dev/null /etc/tender-api-bootstrap.ready
completed=1
echo 'Bootstrap completed. Trigger the GitHub Actions workflow.'
