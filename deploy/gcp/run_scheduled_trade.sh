#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$APP_DIR"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

# 使用 python-dotenv 安全读取开关，避免 bash source 解析特殊字符
LIVE_FLAG="$(uv run --no-sync python -c "
import os
from pathlib import Path
from dotenv import load_dotenv
env = Path('.env')
if env.exists():
    load_dotenv(env, override=False, interpolate=False)
print(os.getenv('SCHWAB_LIVE_TRADING_ENABLED', 'false').strip().lower())
")"

if [[ "$LIVE_FLAG" == "true" ]]; then
  exec uv run --no-sync live-trade --mode live --confirm-live --scheduled
else
  exec uv run --no-sync live-trade --mode preview --scheduled
fi
