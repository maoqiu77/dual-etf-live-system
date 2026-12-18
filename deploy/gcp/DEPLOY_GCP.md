# GCP `us-stock-dca-vm` 网页 SSH 一键部署与运维手册

本方案部署在现有东京服务器 `us-stock-dca-vm` 的独立目录 `/opt/dual-etf-live-system`，使用 `systemd timer` 按美东时区（`America/New_York`，自动切换夏令时/冬令时）定时运行，与 `/opt/us-stock-dca-journal` 完全隔离，**\$0 额外云费**。

---

## 1. 打开 GCP 网页 SSH 终端

1. 在电脑浏览器打开 GCP Compute Engine 虚拟机列表页面（选择你现有的 GCP 项目）。
2. 在 **`us-stock-dca-vm`** 这一行右侧点击 **「SSH」**，等待黑色终端窗口弹出。

---

## 2. 首次部署（复制粘贴执行）

先确认本机代码已推送到你的私有 GitHub 仓库（确保 `.env` 和 `.schwab/` 未被提交！），然后在 GCP 网页 SSH 中执行（把 `<你的私有仓库地址>` 替换为实际地址）：

```bash
sudo mkdir -p /opt/dual-etf-live-system
sudo chown "$USER:$USER" /opt/dual-etf-live-system
git clone <你的私有仓库地址> /opt/dual-etf-live-system
cd /opt/dual-etf-live-system
bash deploy/gcp/install.sh
```

> 也可以不用 Git，直接点击 GCP 网页 SSH 窗口右上角「上传文件」上传打包好的代码压缩包（**打包时务必排除 `.env`、`.venv`、`.schwab/`**）。

---

## 3. 填写 `.env` 密钥（权限 600）

```bash
cd /opt/dual-etf-live-system
nano .env
```

填入：
- `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET`（或钉钉对应项）
- `SCHWAB_APP_KEY` / `SCHWAB_APP_SECRET`
- `SCHWAB_CALLBACK_URL=https://127.0.0.1:8182`
- `SCHWAB_TOKEN_PATH=.schwab/token.json`
- `SCHWAB_ACCOUNT_HASH=`（第 4 步授权拿到后立刻回填锁定账户）
- `SCHWAB_LIVE_TRADING_ENABLED=false`（**先保持 `false` 跑预检验收！**）

按 `Ctrl+O` 回车保存，`Ctrl+X` 退出。

---

## 4. 云端完成首次嘉信 OAuth 授权并锁定账户（30 秒，无需传文件）

```bash
cd /opt/dual-etf-live-system
uv run --no-sync schwab-check --manual-auth --show-account-hash
```

1. 终端会打印一条嘉信登录链接 → 复制到你的电脑或手机浏览器打开。
2. 用**嘉信主交易账户**登录、过 2FA、勾选授权账户点同意。
3. 浏览器会跳转到 `https://127.0.0.1:8182/?code=...`（页面打不开完全正常！）→ 复制浏览器地址栏**整串 URL**，粘回 GCP 网页 SSH 终端按回车即可。
4. 终端立即输出账号、余额、实仓、实时盘口报价及完整 `hashValue` → 把该 `hashValue` 填进 `/opt/dual-etf-live-system/.env` 的 `SCHWAB_ACCOUNT_HASH=` 中（防止以后名下新增账户误选）。

---

## 5. 上线前两步验收（强烈建议先跑 1–2 个交易日）

```bash
cd /opt/dual-etf-live-system
# 1. 验证通知推送
uv run --no-sync live-signal --test-notify
# 2. 验证尾盘全套 16 ETF + $VIX/$VIX3M/$IRX 实时报价（close_same_day 模式必测）
uv run --no-sync schwab-check --check-close-quotes
# 3. 验证完整干跑与 Schwab previewOrder（真实调嘉信校验但不下单）
uv run --no-sync live-trade --mode dry-run
uv run --no-sync live-trade --mode preview
```

> **防重复提醒**：如果你之前在 GitHub 仓库里开启过 `.github/workflows/daily_signal.yml`，启用 GCP `systemd` 定时任务后建议在 GitHub Actions 中禁用该工作流，避免每天收到两份晨报。

当前 `config.yaml` 默认启用 **`execution.timing: close_same_day`（美东尾盘执行）**：
- `dual-etf-trade.timer` 每个工作日于美东 **`15:55:15`**（冬令时次日 04:55:15 BJT / 夏令时次日 03:55:15 BJT）以及半日市 **`12:55:15`**（如平安夜 12-24，非半日市静默退出）触发，拉取当日实时 OHLC 与 `$VIX` 计算信号并在收盘前 15 秒前完成保护性限价单；
- `dual-etf-morning.timer` 每天 `10:47 BJT` 发送前一日收盘复盘晨报与嘉信 7 天 Token 续签检查；
- 盘前提醒 `dual-etf-preopen.timer` 在尾盘模式下自动停用。

在 `SCHWAB_LIVE_TRADING_ENABLED=false` 期间，定时任务仅跑 `preview` 预检；确认一切正常后，把 `.env` 中的：
```bash
SCHWAB_LIVE_TRADING_ENABLED=true
```
保存即可正式切换为**尾盘自动实盘下单**（无需重启 systemd）。

---

## 5.5 拉取最新代码并同步更新定时任务

```bash
export PATH="$HOME/.local/bin:$PATH"
cd /opt/dual-etf-live-system
git pull --ff-only
bash deploy/gcp/install.sh
uv run --no-sync schwab-check --check-close-quotes
```

> **隔离纪律**：切勿在同一个嘉信账户里手动买卖策略映射标的（`SPYM / QQQM / GLDM / TLT / SHY`），否则自动执行器会把它们一并纳入策略仓位管理；账户里已有的其他股票（如 `ANT / ASTS / SNDQ`）不会被触碰。

---

## 6. 每 7 天一次 Token 续签（30 秒）

到期前 48 小时（含周日），飞书/钉钉会自动发黄色提醒卡。打开 GCP 网页 SSH 执行同一条命令续签即可：

```bash
cd /opt/dual-etf-live-system && uv run --no-sync schwab-check --manual-auth --reauth
```

---

## 7. 日常查看日志与紧急一键熔断

```bash
# 查看定时任务下次触发时间
systemctl list-timers 'dual-etf-*'

# 查看最近一次自动交易日志
journalctl -u dual-etf-trade.service -n 100 --no-pager

# 紧急暂停自动交易（二选一，立即生效）
sudo systemctl disable --now dual-etf-trade.timer
# 或者把 .env 里的 SCHWAB_LIVE_TRADING_ENABLED 改回 false
```
