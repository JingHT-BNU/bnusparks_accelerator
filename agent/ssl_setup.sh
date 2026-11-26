#!/usr/bin/env bash
# Issue/renew bnu.jort.top via acme.sh DNS-01 (Tencent Cloud DNSPod).
set -euo pipefail

ENV_FILE="${BNUSPARKS_ACCELERATOR_ENV_FILE:-/etc/bnusparks-accelerator/accelerator.env}"
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

ACME_HOME="${ACME_HOME:-/root/.acme.sh}"
ACME="$ACME_HOME/acme.sh"
DOMAIN="${ACCELERATOR_DOMAIN:-bnu.jort.top}"
EMAIL="${ACME_EMAIL:-bnusparks@163.com}"
SERVER="${ACME_SERVER:-letsencrypt}"
CERT_DIR="${CERT_DIR:-/etc/bnusparks-accelerator/certs}"
KEY_PATH="$CERT_DIR/private.key"
FULLCHAIN_PATH="$CERT_DIR/fullchain.pem"

if [[ -z "${TENCENTCLOUD_SECRET_ID:-}" || -z "${TENCENTCLOUD_SECRET_KEY:-}" ]]; then
  echo "TENCENTCLOUD_SECRET_ID / TENCENTCLOUD_SECRET_KEY missing in $ENV_FILE" >&2
  exit 2
fi

if [[ ! -x "$ACME" ]]; then
  curl -fsSL https://get.acme.sh | sh -s "email=$EMAIL"
fi
if [[ ! -x "$ACME" ]]; then
  echo "acme.sh installation failed" >&2
  exit 3
fi

export Tencent_SecretId="$TENCENTCLOUD_SECRET_ID"
export Tencent_SecretKey="$TENCENTCLOUD_SECRET_KEY"

if ! "$ACME" --list --home "$ACME_HOME" 2>/dev/null | grep -q "$DOMAIN"; then
  "$ACME" --issue --dns dns_tencent -d "$DOMAIN" \
    --keylength ec-256 --server "$SERVER" --home "$ACME_HOME"
fi

mkdir -p "$CERT_DIR"
chmod 700 "$CERT_DIR"
"$ACME" --install-cert -d "$DOMAIN" --ecc --home "$ACME_HOME" \
  --key-file "$KEY_PATH" \
  --fullchain-file "$FULLCHAIN_PATH" \
  --reloadcmd "systemctl reload nginx || true"
chmod 600 "$KEY_PATH"
echo "certificate installed: $FULLCHAIN_PATH"
