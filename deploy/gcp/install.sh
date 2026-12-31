#!/usr/bin/env bash
set -euo pipefail

# 在 GCP Ubuntu 24.04 (us-stock-dca-vm) 上以当前非 root 用户安装并配置 systemd 定时任务
if [[ "${EUID}" -eq 0 ]]; then
  echo "请不要直接用 root 运行本脚本，使用普通登录用户运行（脚本仅在写入 /etc/systemd/system 时调用 sudo）。" >&2
  exit 1
fi

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"

echo "==> 项目目录: $APP_DIR (运行用户: $RUN_USER:$RUN_GROUP)"

# 1. 确保 tzdata 和 uv 已安装
sudo apt-get update -qq
sudo apt-get install -y -qq tzdata curl ca-certificates >/dev/null

if ! command -v uv >/dev/null 2>&1 && [[ ! -x "$HOME/.local/bin/uv" ]]; then
  echo "==> 安装 uv ..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
UV_BIN="$(command -v uv)"
echo "==> uv: $($UV_BIN --version)"

# 2. 同步 Python 3.12 与依赖（冻结锁文件）
cd "$APP_DIR"
"$UV_BIN" python install 3.12
"$UV_BIN" sync --frozen

# 3. 初始化受保护的目录与脚本权限
mkdir -p "$APP_DIR/.schwab/state"
chmod 700 "$APP_DIR/.schwab" "$APP_DIR/.schwab/state"
chmod 755 \
  "$APP_DIR/deploy/gcp/run_morning_job.sh" \
  "$APP_DIR/deploy/gcp/run_preopen_job.sh" \
  "$APP_DIR/deploy/gcp/run_scheduled_trade.sh" \
  "$APP_DIR/deploy/gcp/run_ops_panel.sh"

if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  chmod 600 "$APP_DIR/.env"
  echo "==> 已从 .env.example 创建 $APP_DIR/.env (权限 600)，请务必填入你的真实密钥。"
else
  chmod 600 "$APP_DIR/.env"
fi

# 4. 读取当前执行时点配置（close_same_day 尾盘 / next_open 开盘）并校验 systemd 时区调度
EXEC_TIMING="$("$UV_BIN" run --no-sync python -c "from dual_etf_live.config import load_config; print(load_config('config.yaml').execution.timing)")"
echo "==> 执行模式 (config.yaml execution.timing): $EXEC_TIMING"

systemd-analyze calendar "*-*-* 10:47:00 Asia/Shanghai" >/dev/null
if [[ "$EXEC_TIMING" == "close_same_day" ]]; then
  systemd-analyze calendar "Mon..Fri 12:55:15 America/New_York" >/dev/null
  systemd-analyze calendar "Mon..Fri 15:55:15 America/New_York" >/dev/null
else
  systemd-analyze calendar "Mon..Fri 08:37:00 America/New_York" >/dev/null
  systemd-analyze calendar "Mon..Fri 09:31:10 America/New_York" >/dev/null
fi

# 5. 安装 systemd units（非 root、UMask=0077、NoNewPrivileges、超时上限）
install_unit() {
  local name="$1"
  local content="$2"
  printf '%s\n' "$content" | sudo tee "/etc/systemd/system/${name}" >/dev/null
}

install_unit "dual-etf-morning.service" "[Unit]
Description=Dual ETF Live System - Morning Digest & Daily Schwab Token Check
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=300
ExecStart=${APP_DIR}/deploy/gcp/run_morning_job.sh"

install_unit "dual-etf-morning.timer" "[Unit]
Description=Run Dual ETF Morning Digest & Token Check Daily at 10:47 Asia/Shanghai

[Timer]
OnCalendar=*-*-* 10:47:00 Asia/Shanghai
Persistent=false
AccuracySec=15s

[Install]
WantedBy=timers.target"

install_unit "dual-etf-preopen.service" "[Unit]
Description=Dual ETF Live System - Pre-Open Alert & Schwab Token Check
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=300
ExecStart=${APP_DIR}/deploy/gcp/run_preopen_job.sh"

install_unit "dual-etf-preopen.timer" "[Unit]
Description=Run Dual ETF Pre-Open Alert at 08:37 America/New_York (Mon-Fri, auto DST)

[Timer]
OnCalendar=Mon..Fri 08:37:00 America/New_York
Persistent=false
AccuracySec=15s

[Install]
WantedBy=timers.target"

if [[ "$EXEC_TIMING" == "close_same_day" ]]; then
  install_unit "dual-etf-trade.service" "[Unit]
Description=Dual ETF Live System - Schwab Close Execution (15:55 ET / half-day 12:55 ET)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=600
ExecStart=${APP_DIR}/deploy/gcp/run_scheduled_trade.sh"

  install_unit "dual-etf-trade.timer" "[Unit]
Description=Run Dual ETF Schwab Close Execution at 15:55:15 ET (and 12:55:15 ET for NYSE half-days, auto DST)

[Timer]
OnCalendar=Mon..Fri 12:55:15 America/New_York
OnCalendar=Mon..Fri 15:55:15 America/New_York
Persistent=false
AccuracySec=5s

[Install]
WantedBy=timers.target"
else
  install_unit "dual-etf-trade.service" "[Unit]
Description=Dual ETF Live System - Schwab Open Execution (preview by default, live when enabled)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=600
ExecStart=${APP_DIR}/deploy/gcp/run_scheduled_trade.sh"

  install_unit "dual-etf-trade.timer" "[Unit]
Description=Run Dual ETF Schwab Execution at 09:31:10 America/New_York (Mon-Fri, auto DST)

[Timer]
OnCalendar=Mon..Fri 09:31:10 America/New_York
Persistent=false
AccuracySec=5s

[Install]
WantedBy=timers.target"
fi

install_unit "dual-etf-ops.service" "[Unit]
Description=Dual ETF private operations panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
Restart=on-failure
RestartSec=5
ExecStart=${APP_DIR}/deploy/gcp/run_ops_panel.sh

[Install]
WantedBy=multi-user.target"

sudo systemctl daemon-reload
if [[ "$EXEC_TIMING" == "close_same_day" ]]; then
  sudo systemctl disable --now dual-etf-preopen.timer 2>/dev/null || true
  sudo systemctl enable --now dual-etf-morning.timer dual-etf-trade.timer
else
  sudo systemctl enable --now dual-etf-morning.timer dual-etf-preopen.timer dual-etf-trade.timer
fi

echo ""
# 独立启用面板；未配置 Access 时不启动，也不影响原有定时任务。
if grep -Eq '^[[:space:]]*CF_ACCESS_(TEAM_DOMAIN|AUD)=.+' .env; then
  if "$UV_BIN" run --no-sync python -c 'from dual_etf_live.ops_panel import load_ops_panel_config; load_ops_panel_config()'; then
    sudo systemctl enable dual-etf-ops.service
    sudo systemctl restart dual-etf-ops.service
  else
    sudo systemctl disable --now dual-etf-ops.service
    echo '面板配置无效，已停用。' >&2
    exit 1
  fi
else
  sudo systemctl disable --now dual-etf-ops.service
  echo '尚未配置 Cloudflare Access，跳过面板启动。'
fi

echo "✅ 安装完成！当前已激活的定时任务："
systemctl list-timers 'dual-etf-*' --no-pager
echo ""
echo "下一步："
echo "  1. 确认 $APP_DIR/.env 已填入飞书/钉钉与 Schwab App Key / Secret（验收阶段保持 SCHWAB_LIVE_TRADING_ENABLED=false）"
echo "  2. 首次授权（已授权可跳过）: cd $APP_DIR && uv run --no-sync schwab-check --manual-auth --show-account-hash"
echo "  3. 验证尾盘全量行情/盘口:    cd $APP_DIR && uv run --no-sync schwab-check --check-close-quotes"
echo "  4. 本地演练验证:             cd $APP_DIR && uv run --no-sync live-trade --mode preview"

# Optional independent resident event worker. Never enable a live worker here.
if "$UV_BIN" run --no-sync python -c 'from dotenv import dotenv_values; raise SystemExit((dotenv_values(".env", interpolate=False).get("AI_EVENT_MONITOR_ENABLED") or "").strip().lower() != "true")'; then
  install_unit "dual-etf-ai-event.service" "[Unit]
Description=AI event monitor (paper only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
CPUWeight=25
Nice=5
Restart=on-failure
RestartSec=15
ExecStart=${APP_DIR}/deploy/gcp/run_ai_event_monitor.sh

[Install]
WantedBy=multi-user.target"
  sudo systemctl daemon-reload
  sudo systemctl enable dual-etf-ai-event.service
  sudo systemctl restart dual-etf-ai-event.service
else
  sudo systemctl disable --now dual-etf-ai-event.service 2>/dev/null || true
fi
