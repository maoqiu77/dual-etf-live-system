# 私有交易控制台 · Cloudflare Access + Tunnel

仅用于本人运维。源站只监听 `127.0.0.1:8787`，不需要打开 GCP 的入站 HTTP、HTTPS 或 8787。网页不能立即发起实盘订单；**恢复开关会允许下次定时任务真实交易**。开关不撤单、不中断正在运行的任务。修改前核对券商订单和当前交易窗口。

## 1. 找回账号并托管 DNS

- 先在常用邮箱搜索 Cloudflare，在 [登录页](https://dash.cloudflare.com/login) 尝试原登录方式或 Forgot your password。没收到邮件不代表未注册，检查垃圾箱、其他邮箱。确无账号再[注册](https://dash.cloudflare.com/sign-up)，为控制台和收验证码的邮箱启用多因素认证。
- 添加根域名（不是 ops 子域），选 Free。对照 Spaceship 记录补齐需保留的 MX、TXT、CNAME 等，不要恢复旧站指向交易机的 A 记录。若有 DNSSEC，按 [迁移指南](https://developers.cloudflare.com/dns/zone-setups/full-setup/setup/) 先处理注册商旧 DS，待生效再换 NS，激活后可重新启用。
- Spaceship → Domain Manager → 域名 → Nameservers → Custom，替换为 Cloudflare 给出的两条 NS；域名仍在 Spaceship 续费。等待 Cloudflare 显示 Active，不必关停 VM。

## 2. 先配置 Access，再发布路由

1. [Zero Trust](https://one.dash.cloudflare.com/) 选择 Free，设置团队名称；记下团队域名 `your-team.cloudflareaccess.com`（不是业务域名）。按页面提示确认计划费用。登录方式启用 One-time PIN 或配置自己的身份提供商。
2. Access → Applications → Add an application → Self-hosted，保护主机名 `ops.example.com`（替换为你的子域名），Path 留空以覆盖全部路径，包括 `/api` 与 `/schwab/callback`。添加 Allow → Include → Emails → 仅本人完整邮箱；不要用 Everyone 或 Bypass。建议短会话和具备 MFA 的身份提供商。保存并复制应用的 Application Audience (AUD) Tag。参考 [Access 应用](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)。
3. Networks → Connectors → Cloudflare Tunnels → Create a tunnel → Cloudflared。按控制台的 Debian/Ubuntu、相应架构指引在 GCP 网页 SSH 安装 `cloudflared` 并注册服务。安装命令携带隧道令牌，勿截图、转发、提交到 Git 或留在共享历史中。等连接显示 Healthy。参见 [Tunnel 指引](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/)。先不添加公开路由。

## 3. 代码与配置

先在 Mac 核查改动、运行测试后推送到自己的私有仓库（仅列出面板相关文件，不要 `git add .`）：

```bash
uv run pytest -q
git add .env.example pyproject.toml uv.lock src/dual_etf_live/{ops_panel,ops_panel_ui,notifier,trade_cli,schwab_cli}.py deploy/gcp/{install.sh,run_ops_panel.sh,DEPLOY_OPS_PANEL.md} tests/test_ops_panel.py
git diff --cached --stat
# 核对没有私密信息后再执行
git commit -m 'Add Access-protected private operations console'
git push origin main
```

在非执行时段进入 GCP 网页 SSH（原部署用户），先确认项目代码已推送。安装脚本同步依赖并按原策略配置重新安装定时器，不会为你选择实盘模式。

```bash
cd /opt/dual-etf-live-system
git pull --ff-only
nano .env
```

保留原有配置，包括嘉信回调、锁定账户哈希及实盘状态。仅增加或更新下列键，不要重复。不要把真实值发给别人：

```dotenv
OPS_PANEL_PUBLIC_URL=https://ops.example.com
OPS_PANEL_HOST=127.0.0.1
OPS_PANEL_PORT=8787
OPS_PANEL_SCHWAB_CALLBACK_URL=
CF_ACCESS_TEAM_DOMAIN=your-team.cloudflareaccess.com
CF_ACCESS_AUD=替换为应用AUD
CF_ACCESS_ALLOWED_EMAILS=替换为本人的登录邮箱
```

```bash
chmod 600 .env
bash deploy/gcp/install.sh
systemctl is-active dual-etf-ops.service
systemctl list-timers 'dual-etf-*' --no-pager
curl -fsS http://127.0.0.1:8787/healthz
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/
```

预期分别为 `active`、原有定时器、`{"ok":true}`、`401`。不要为排错关闭认证。面板只读当前系统用户有权访问的日志；如不足，先用 SSH 核查，不必给登录用户增加全系统日志权限。不要启用 Flask debug 或记录请求 URL。当前内置 Werkzeug 服务器仅适合受限试用，不是加固的生产 WSGI 服务器；正式长期运行前需评估生产 WSGI 部署、隔离服务权限和日志留存，避免与实盘进程共用权限的风险。

## 4. 接通和验收

- 隧道 → Published application routes（或 Public Hostnames）→ `ops.example.com`，服务 HTTP、地址 `127.0.0.1:8787`，不要创建直指 VM 的 A 记录。保持 Cloudflare 缓存绕过该主机，不要对回调 URL 开启查询参数日志。
- 用无痕窗口先确认看到 **Access 登录**，不是面板；未授权邮箱不得进入。本人登录后按需刷新账户，核对脱敏账号、资金与定时器。只用演练验收；预检会调券商预检 API。**不要为了测试点击恢复实盘。**
- 无法登录先检查 Access 策略、团队域名、AUD、邮箱和服务器时钟。配置变动后 `sudo systemctl restart dual-etf-ops.service`。仅关闭面板用 `sudo systemctl disable --now dual-etf-ops.service`，并移除对应路由；这不会停止交易调度。若以后运行安装脚本且 Access 配置仍在，面板会再次启用。

## 5. 续签

默认不改嘉信开发者后台。避开交易任务，使用面板的手动方式，在嘉信完成登录和二次验证后，把浏览器返回的**完整地址**仅粘贴到本人已登录的私有面板，不要发给聊天、邮件或客服。状态限时 10 分钟、一次有效；授权码可能更早过期。除非确认本人账户已锁定且面板可信，否则继续用原 SSH 方式。网页续签未成功需及时复核原授权是否仍有效。

可选自动回跳：修改嘉信应用可能触发重新审批，休市周末也不能保证审批时长。确认能承受中断并有备用操作方案后，按开发者后台当前要求保留旧回调并追加 `https://ops.example.com/schwab/callback`（若界面要求逗号列表，用英文逗号、不加空格）。等应用恢复 Ready for use 后才填入 `OPS_PANEL_SCHWAB_CALLBACK_URL` 并重启面板。仍须本人登录嘉信授权；回调也必须受 Access 保护，不可设置绕过规则。
