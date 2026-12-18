#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$APP_DIR"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

rc=0

# 1. 发送晨报（从嘉信只读接口同步最新实仓；周日与休市日自动静默）
uv run --no-sync live-signal --mode morning_digest --use-schwab-positions || rc=$?

# 2. 每日检查嘉信 7 天 Refresh Token（含周日与文件缺失检测；不足 48 小时或缺失自动告警）
uv run --no-sync schwab-check --token-only --notify-expiring --warn-hours 48 || rc=$?

exit "$rc"
