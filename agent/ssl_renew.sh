#!/usr/bin/env bash
set -euo pipefail
ACME_HOME="${ACME_HOME:-/root/.acme.sh}"
"$ACME_HOME/acme.sh" --cron --home "$ACME_HOME"
