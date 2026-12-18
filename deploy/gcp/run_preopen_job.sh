#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$APP_DIR"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

rc=0

# 1. 发送盘前极简提醒（从嘉信只读接口同步最新实仓；无操作或休市日静默）
uv run --no-sync live-signal --mode pre_open_alert --use-schwab-positions || rc=$?

# 2. 盘前最后复查 Token 是否临期/过期/缺失
uv run --no-sync schwab-check --token-only --notify-expiring --warn-hours 24 || rc=$?

exit "$rc"
