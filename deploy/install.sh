#!/usr/bin/env bash
# Run as root on the Orange Pi from the repository root.
# Example: sudo bash deploy/install.sh
set -euo pipefail

APP_DIR="/opt/bnusparks-accelerator"
ENV_DIR="/etc/bnusparks-accelerator"
ENV_FILE="$ENV_DIR/accelerator.env"
SERVICE_USER="${SERVICE_USER:-orangepi}"
DOMAIN="${DOMAIN:-bnu.jort.top}"

if [[ "$(id -u)" != "0" ]]; then
  echo "run as root" >&2
  exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo "missing $ENV_FILE" >&2
  echo "copy env.example to $ENV_FILE, fill secrets, chmod 600" >&2
  exit 2
fi
chmod 600 "$ENV_FILE"

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  nginx python3 python3-venv python3-pip curl openssl ca-certificates cron

id "$SERVICE_USER" >/dev/null 2>&1 || { echo "user $SERVICE_USER missing" >&2; exit 3; }

mkdir -p "$APP_DIR" "$ENV_DIR" /srv/bnusparks/materials /srv/bnusparks/by-id /var/lib/bnusparks-accelerator
cp -a agent deploy requirements.txt env.example "$APP_DIR"/
chmod 755 "$APP_DIR"/agent/*.sh
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# Render Nginx config from the same env file.
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
# 鉴权子请求按域名访问公网主站，需要 nginx 运行期 DNS。
DNS_RESOLVERS="${DNS_RESOLVERS:-$(awk '/^nameserver/{print $2}' /etc/resolv.conf | tr '\n' ' ')}"
DNS_RESOLVERS="${DNS_RESOLVERS:-1.1.1.1 8.8.8.8}"
export DNS_RESOLVERS
python3 - "$APP_DIR/deploy/nginx/bnu.jort.top.conf" "/etc/nginx/sites-available/bnu.jort.top" <<'PY'
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
text = src.read_text(encoding="utf-8")
public_base = os.environ.get("BNUSPARKS_PUBLIC_BASE_URL", "https://bnusparks.cn").rstrip("/")
# 固定来源 IP（如 WireGuard 隧道）时把内部地址指向隧道 IP；默认仍走公网域名。
internal_base = (os.environ.get("BNUSPARKS_PUBLIC_INTERNAL_URL") or public_base).rstrip("/")
replacements = {
    "__SERVER_NAME__": os.environ.get("ACCELERATOR_DOMAIN", "bnu.jort.top"),
    "__CERT_DIR__": os.environ.get("CERT_DIR", "/etc/bnusparks-accelerator/certs"),
    "__PUBLIC_BASE_URL__": public_base,
    "__PUBLIC_HOST__": urlsplit(public_base).hostname or "",
    "__INTERNAL_BASE_URL__": internal_base,
    "__INTERNAL_SECRET__": os.environ.get("BNUSPARKS_ACCELERATOR_SECRET", ""),
    "__DNS_RESOLVERS__": os.environ.get("DNS_RESOLVERS", "1.1.1.1 8.8.8.8").strip(),
}
for key, value in replacements.items():
    text = text.replace(key, value)
dst.write_text(text, encoding="utf-8")
PY
ln -sfn /etc/nginx/sites-available/bnu.jort.top /etc/nginx/sites-enabled/bnu.jort.top
chown root:www-data /etc/nginx/sites-available/bnu.jort.top
chmod 640 /etc/nginx/sites-available/bnu.jort.top

# Install systemd units.
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR" /srv/bnusparks /var/lib/bnusparks-accelerator
chmod 755 /srv/bnusparks /srv/bnusparks/materials /srv/bnusparks/by-id

# Certificate must exist before nginx can start.
bash "$APP_DIR/agent/ssl_setup.sh"
nginx -t
systemctl enable nginx
systemctl restart nginx

systemctl enable --now bnusparks-accelerator-agent.service
systemctl enable --now bnusparks-accelerator-ddns.timer
systemctl enable --now bnusparks-accelerator-cache.timer
systemctl enable --now bnusparks-accelerator-cert.timer
systemctl start bnusparks-accelerator-ddns.service || true

echo "installed. Check:"
echo "  systemctl status bnusparks-accelerator-agent nginx"
echo "  curl -I https://$DOMAIN/healthz"
