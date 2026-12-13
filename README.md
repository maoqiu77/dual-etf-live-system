# 双策略收盘监控 · 嘉信国际手动执行

本工具只读公开日线，发送飞书互动卡片或钉钉 Markdown，**不会登录券商、查询实仓或自动交易**。美股交易日 T 正式收盘后生成目标，在下一 NYSE 交易日常规开盘手工执行。每日从历史行情重算，不依赖本地数据库。手机上的晨报和盘前提醒可能是**同一批单**，按收盘日和目标总股数核对，不要执行两次。

## 1. 本机先预览（Mac）

1. 打开「终端」。用 `uv --version` 确认有 uv；没有就按 [uv 安装说明](https://docs.astral.sh/uv/getting-started/installation/) 安装，已装 Homebrew 也可 `brew install uv`。Git 用 `git --version` 检查。
2. 打开本项目目录（不要在上层研究目录操作）。从其他位置克隆请自行调整第一行：

```bash
cd '/Users/yaochengzhi/Documents/股票策略回测/dual-etf-live-system'
uv python install 3.12
uv sync --frozen
uv run pytest -v
uv run live-signal --mode morning_digest --dry-run
uv run live-signal --mode pre_open_alert --dry-run
uv run live-signal --test-notify --dry-run
```

3. `--dry-run` 只在终端显示两套卡片，不发机器人。周末也会预览最近已确认收盘的行情；看顶部「正常调度」判断正式任务是否静默。`--test-notify` 不拉行情，预览的「成功」标题不等于已送达。历史演练例：`uv run live-signal --as-of 2025-04-08 --dry-run`，不允许实发历史回放，休市日和未来日期也不接受。
4. 先核对信号日、执行日、资金、实仓来源。红色是有净单，绿色是无操作，黄色是数据异常，蓝色仅测试。**无操作不代表首次使用的账户已到位。**

## 2. 配置资金和实仓（只改 `config.yaml`）

- `portfolio.capital_usd: 30000.0` 是**示例**，不是系统读到的账户余额。前 4–8 周填总计划资金的 20%–30%，确认推送、成交偏差和风险承受力后再逐步提高。改资金、策略权重或 SGOV 开关时同步填真实持仓，否则昨天也会按新参数重算，可能看不到需要补的单。
- 首次空仓：把顶层那一行改成 `actual_shares: {SPY: 0, QQQ: 0}`。已有仓位例如 `actual_shares: {SPY: 10, QQQ: 8, GLD: 2}`。只写本策略管理的整股，非空映射中**没写的标的视作 0 股**。不要填账号、密码、负数、碎股或未成交委托。每次成交、部分成交、漏单、拆股后核实并更新；云端要提交到默认分支，单改本地无效。
- `actual_shares: null` 或 `{}` 表示以昨日理论股数为基准，不是全空仓。昨日用昨日未复权收盘价，今日用今日未复权收盘价；都以 `floor(资金 × (1−现金缓冲) × 合并权重 / 收盘价)` 取整。理论模式不会跟踪漏单、分红现金或忽略的小漂移；如实仓偏离，先填实仓再复核。
- 默认 `cash_buffer: 0.015`，预留 1.5% 应对高开，不保证够用。清仓、新建不防抖；其余非零差额只有**同时**低于 `min_trade_usd: 300` 且权重变化低于 `min_weight_change_pct: 0.015` 才 HOLD。实际持仓模式按今收市值/可投资额还原基准权重。高价 ETF 即使一股也可能达到金额阈值。HOLD 的执行量为 0，目标列仍列理论值。资金区列策略权重和取整后市值，USD 现金含缓冲及取整余款，非券商实际余额。
- 一期 `cash_management.enable_sgov: false`，未分配资金留美元。二期改 `true` 才多抓 SGOV，用可投资额乘剩余权重买整股，仍留缓冲。开关变化先核对实际 SGOV；关掉后工具不管理该标的。先确认账户交割规则及是否有 Margin 权限，**不借钱、零杠杆**。

## 3. 建机器人、测试手机接收

仅用受信任的私密群，资金和目标持仓会显示在群里。两渠道任选其一或都开；菜单名称随客户端和企业权限不同，缺入口时请管理员确认自定义机器人可用。

1. **飞书**：建群 → 群设置 → 群机器人 → 添加机器人 → 自定义机器人 → 填名称「双策略监控」。建议在安全设置启用签名校验，分别复制完整 Webhook 地址和签名密钥。飞书使用秒级时间戳。
2. **钉钉**：群设置 → 智能群助手/机器人 → 添加机器人 → 自定义 → 选群并命名。安全设置优先「加签」，复制 `SEC` 开头的完整密钥和含 `access_token` 的完整 Webhook。钉钉用毫秒时间戳。若启用关键词，可用所有卡片共有的「双策略」。GitHub 托管运行器出口 IP 会变化，若组织强制固定 IP，先让管理员确认合规的运行环境。
3. 本地首次执行 `cp -n .env.example .env && chmod 600 .env`，用编辑器打开 `.env`，在等号后粘贴对应值；不启用的留空。不要把密钥发到聊天、提交到 Git、放入 YAML 或命令行。已有环境变量优先于 `.env`。

| 环境变量 / Repository Secret | 值 |
|---|---|
| `FEISHU_WEBHOOK_URL` | 飞书完整 HTTPS 地址 |
| `FEISHU_WEBHOOK_SECRET` | 飞书启用签名时必填 |
| `DINGTALK_WEBHOOK_URL` | 钉钉完整 HTTPS 地址，不要预先附加 sign |
| `DINGTALK_WEBHOOK_SECRET` | 钉钉启用加签时必填 |

4. 执行 `uv run live-signal --test-notify`，这是**真实外发**。核对每个启用渠道终端是否确认成功，并在一分钟内检查手机蓝卡、群通知和免打扰设置。失败时核查 URL 与密钥是否配对、系统时间、机器人是否被移除、关键词和 IP 策略。一个渠道失败仍尝试另一个，退出码非零；不自动重发以免重复。泄露时立即重建机器人或轮换密钥，并更新本地与云端。

## 4. 部署私有 GitHub Actions

1. 登录 GitHub → 右上角 `+` → New repository → 名称 `dual-etf-live-system` → **Private** → 不初始化 README、license 或 gitignore → Create。不要上传整个股票研究文件夹。确认默认分支为 `main`。
2. 在本项目根目录执行（用自己的用户名替换 `YOUR_NAME`；若用 GitHub Desktop，可直接添加该本地库并选择私有发布）：

```bash
git init -b main
git check-ignore .env
git add .github .gitignore .python-version .env.example config.yaml pyproject.toml uv.lock README.md src tests
git status --short
# 暂停核对：只有模板 .env.example，没有 .env、虚拟环境或研究数据，再继续
git commit -m 'Add dual ETF daily monitoring'
git remote add origin https://github.com/YOUR_NAME/dual-etf-live-system.git
git push -u origin main
```

3. 首次推送按 Git 提示完成 GitHub 授权，切勿把令牌写进远端 URL。打开仓库 Settings → Secrets and variables → Actions → **New repository secret**，按上表逐项新建（Name 完全一致，Secret 只填值，无引号、无变量名）。本机 `.env` 不会自动同步。限制仓库写权限，审查工作流变更，避免在日志中打印环境变量。
4. Settings → Actions → General 确认允许运行工作流及 `actions/checkout`、`astral-sh/setup-uv`。网页或手机浏览器 → Actions → Dual ETF Live Signal → Run workflow → 选 `main`，`mode=test_notify`，`dry_run` 和 `force` 均不勾 → Run。App 若无运行按钮用浏览器桌面版。检查任务绿色和手机蓝卡。再选 `morning_digest` 或 `pre_open_alert` 勾 `dry_run` 预览；日志会显示资金与股数，只限可信成员查看。`force` 可解除休市或无操作静音，可能重复发卡；不会绕过行情核验或允许过期下单，平常不要勾。
5. 工作流在默认分支生效，无需 Mac 长期开机。暂停：Actions → 对应工作流 → `…` → Disable workflow。恢复用 Enable workflow。修改持仓可在 GitHub 打开 `config.yaml` → 铅笔 → 编辑 → Commit changes → 确认默认分支；之后本地先 `git pull --ff-only` 同步。

| 北京时间（全年固定） | UTC Cron | 模式与防打扰 |
|---|---|---|
| 周二至周六 11:00 | `0 3 * * 2-6` | `morning_digest`：昨日为 NYSE 交易日才发，含无操作心跳 |
| 周一至周五 21:00 | `0 13 * * 1-5` | `pre_open_alert`：今晚开市且有净买卖才发；行情异常仍告警 |

周五收盘 → 周六日报 → 周一盘前提醒；若周一休市则顺延至周二，不在周一晚催单。交易日历考虑提前收盘和执行日夏令时。GitHub 定时任务可能排队、延迟甚至漏跑，不保证整点送达；关注 Actions 失败通知和私有仓库免费分钟额度，超额可能收费。**没有消息不等于无操作**：缺少应有日报先查 Actions，在开盘前本地干跑复核；错过执行窗不要把旧信号当下一日订单。

## 5. 嘉信国际手动执行清单

1. **何时**：只用 T+1 Regular Open。美东 09:30 常规开盘，等 1–3 分钟以避开集合竞价瞬间的点差和跳动。夏令时北京 **21:31–21:33**，冬令时 **22:31–22:33**。以卡片的执行日期为准。不用凌晨 02:30 盘中价预判收盘 IBS，不做流动性偏薄的 24h EXTO 夜盘。窗口内仍可能有宽点差、停牌或跳空。
2. **核对**：嘉信网页版 / App / thinkorswim 选正确账户 → Positions 与 Orders 核对已持股数、未成交委托，再查可用及已交割现金。仅看合并净单，不要按两个子策略各下一单。**先 SELL，确认所有卖单成交，再 BUY**。HOLD 不下单。买卖数量填净变动绝对值，不是目标总数。若不一致，先更新实仓并重新预览。
3. **下单**：Trade → Stocks & ETFs → 输入代码 → Buy / Sell → 整股数 → 选常规时段、`Limit`、`Day`。保护性可成交限价单以**实时**卖一 Ask 上浮 0.05%–0.10% 买，或买一 Bid 下浮 0.05%–0.10% 卖。例：Ask 705.00 可挂买 705.50，Bid 705.00 可挂卖 704.50。按允许报价步长取整，Review 检查方向、数量、限价、费用及资金，再手工提交。限价限定最差价格，不保证成交或全部成交。昨收区间只是计算示例，不是实时报价。
4. **备选**：确实无法盯盘且券商、品种和账户支持时，可在开盘前 5–25 分钟查 thinkorswim 的 OPG / MOO 开盘集合竞价及截止规则；开盘市价单不保护价格，CPI、非农等跳空风险日尤其优先开盘后限价。不要同时挂两套订单。
5. **收尾**：在 Order Status 核对成交与余单，记录实际股数和滑点。现金账户美股通常 T+1 交割，卖出成交不等于资金已交割；用未交割款买入后在付款资金交割前又卖出，可能触发 GFV（Good Faith Violation）。核对 Settled Funds，避免当晚买入又卖出；资金不足不要透支。遵守预定规则，不随意延长反弹引擎的 4 日时限或主观跳过 IBS 低位信号；数据、持仓或资金不符时先停下核实。

## 6. 策略、验证与排障

- 默认 50% S1_IBS：SPY/QQQ 各占组合 25%，复权日内位置严格 `<0.20` 入、`>0.80` 出，等于阈值保持。50% Flagship_LO：正常全持 SPY，下跌时纯多头避险和超卖反弹叠加，超过子仓预算按比例缩放。压力点依次是回撤、长均线、多月动量、VIX、九行业广度。冷静 5 日或快速修复退出。
- A 在 SHY、GLD、TLT 中筛选趋势和跑赢现金者，前二按波动预算分配。**冻结源码的 10 日计数是先检查后递增**：进入日重平衡，随后 10 个交易日保持，第 11 个交易日再检查；倒计时按这一实现，不擅自改成相隔 10 日。今日合格不等于今日入选。B 进场锁定规模，信号日计 0，下一开盘第 1 日；满 4 日收盘发退出信号，再下一开盘执行。可提前退出，退出 B 不一定清空合并 SPY。
- 行情来自 yfinance，默认回看 1500 自然日，至少 300 交易日。16 ETF 与 VIX、VIX3M、IRX；ETF 复权高低开共用 Adj Close / Close，下单只用 Close。IRX 滞后一天、负值截零再转日率。宏观序列最多向前沿用 3 日，但 SPY、QQQ、VIX 必须有目标日原始有效收盘；按 NYSE 实际收盘加 15 分钟确认。失败默认首次加 3 次重试，间隔 2、4、8 秒。黄色卡片时不下单，核对 Yahoo、日历与券商；不要通过降低预热或改日期绕过告警。退出码 0 表示成功或静默，1 表示行情或发送失败，2 表示参数/配置问题。
- 本地逐位验收：在同级保留 `etf-swing-research` 和 `drawdown-regime-research` 及已获授权的 `data/holdout`、`data/sealed_holdout` 完整历史，执行 `uv run pytest -vs tests/test_parity_with_research.py`。测试只读缓存且禁止写回字节码；不下载或修改研究数据。检验 2024-01-01 至 2026-12-11 的 740 个交易日，比较同输入下收盘**目标权重**的 float64 位模式，不是实际成交、收益率或持仓市值比例。独立克隆无同级仓库时外部对照会标为跳过，不构成通过验收；云端运行信号无需研究库。行情事后修订、起始历史不同、整股取整及真实滑点都可能造成实盘与历史差别，历史一致不保证未来收益。
