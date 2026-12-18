# portfolio-management

面向个人与固定协作者的多账户投资组合管理工具，支持 **飞书多维表（`storage.backend: feishu`，兼容默认）** 与 **本地 WAL SQLite 主库（`storage.backend: sqlite`）** 双存储后端。核心目标是每天为一个或多个账户计算并记录独立份额法 NAV，输出仓位分布，并保留可审计的持仓快照。

当前产品形态是 **CLI + 本地 HTTP 服务**（同机 loopback `/api/v1/*` 供 OM 消费，可选私网 `/api/lynx/v1/*` 供 Lynx 前端通过 Bearer Token + CIDR 鉴权读写）。`skill_api.py` 只作为历史 Python/Skill 兼容 adapter，不再是主业务路径。

## 核心能力

- 记录交易、现金流、持仓和 `nav_history`
- 通过只读 `/api/v1/cash-flows` 向 OM 提供完整的账户现金流事实与校验结果；不触发持仓写入
- 多账户日净值任务：自动跳过周末和配置的法定节假日
- 写入前审计 `nav_history` 同账户同日期重复记录
- 写入前阻断待补齐的人工 `cash_flow` 行
- 通过 Futu OpenD 同步折算后的账户现金、独立货币基金、股票/ETF 和多空期权
- 手工 cash flow 经 15 分钟发现、逐条预览和显式确认后更新同币种 CASH
- 统计仓位分布，生成日报 payload 和本地 HTML 产物
- 通过 `config.yaml` 和 systemd timer 部署到 Linux 长期运行

## 入口

- 日常 CLI：`./pm`
- 本地服务：`scripts/service.py` / `src/service/http.py`
- 服务应用边界：`src/service/application.py`
- 日净值任务：`./pm daily-job`
- 日报 HTML：`scripts/publish_daily_report.py`
- 架构图：`docs/architecture.md`、`docs/dependency-graph.md`
- Linux 部署：`docs/deploy-linux.md`
- Linux 已准备版本的激活与历史自动维护：`./pm service upgrade --help`；默认预览，
  确认升级并通过验收后自动维护旧版本，保留当前及实际前序；完整步骤见 Linux 部署文档。
- Schema：`docs/schema.md`、`docs/migrations.md`

## 非富途持仓变动回执

`pm holdings changes` 观察飞书表内的非富途股票和非 MMF 基金数量／身份变化，
不查询券商或改写持仓。后台默认关闭，先在 `holdings.change_monitor.accounts`
显式填写账户，再预览并静默建立基线：

```bash
./pm holdings changes init --json
./pm holdings changes init --apply --confirm --json
./pm holdings changes scan --json
./pm holdings changes scan --apply --confirm --json
./pm holdings changes status --json
```

首次初始化不发送历史持仓；真实 scan 会持久结算变化并尝试发送 Agent 回执。
持续运行需另行启用 `holdings.change_monitor.enabled` 及已有 listener，默认 2 秒合并、
60 秒核对、120 秒无后台成功观测标 stale。单次成功不代表后台运行或消息已送达。
完整操作、重复身份 gap、删除确认和回滚边界见
[监听操作手册](docs/holdings-event-listener-runbook.md#non-futu-holdings-change-monitor)。

## 快速开始

```bash
python3 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
```

编辑 `config.yaml`，至少配置飞书应用和核心表：

```yaml
feishu:
  agent:
    app_id: ""       # 原 Agent 机器人：全部 Base 读写和消息/回执
    open_id: ""      # 回执接收人
  listener:
    app_id: ""       # 仅 holdings/cash-flow 事件订阅和长连接入口
  app_token: ""
  tables:
    holdings: ""
    nav_history: ""
    cash_flow: ""
    holdings_snapshot: ""
```

两个 App Secret 都不写入 YAML。Linux 生产环境分别通过 systemd encrypted
credential `pm-feishu-agent-app-secret` 和
`pm-feishu-listener-app-secret` 注入。完整配置、迁移和轮换步骤见
`docs/deploy-linux.md`。如果表配置写成 `app_token/table_id`，可以不单独配置
`feishu.app_token`。真实密钥、运行缓存和报告产物不要提交到仓库。

检查配置：

```bash
./pm ls                 # 配置、账户映射、当前 Python 的 Futu SDK 和下一步；不连接外部服务
./pm config init        # 配置不存在时预览从 config.example.yaml 创建
./pm config init --apply --confirm  # 仅首次创建；不会覆盖已有配置
./pm config inspect --json
./pm config doctor --json
```

`pm` 不带参数等同于 `pm ls`。`config init` 只创建非密钥模板，使用权限
`0600`；填写实际账户和非密钥配置后，再运行 `config doctor`。Agent/Listener
Secret 仍按部署环境的 systemd credential 或 macOS Keychain 流程交付，不能放进
命令参数或 YAML。`config inspect` 只显示 Futu 映射中的 PM 账户名，不输出
broker `acc_id`。

## 日常命令

只读查询：

```bash
./pm accounts --json
./pm holdings --account lx --json
./pm cash --account lx --json
./pm nav --account lx --json
./pm positions distribution --account lx --json
# 合并 lx/sy 相同标的，并将现金和货币基金合并为“现金及等价物”
./pm positions distribution --accounts lx,sy --group-cash --json
./pm nav duplicates --json
./pm quality status --json
# 首次配置显式 Futu 账户映射；输出包含敏感 acc_id，不得记录或提交
./pm futu accounts --market US --json
```

质量 producer 由受控定时任务执行 `pm quality refresh --json`，原子发布最近一次
`investment.quality_status.v1` artifact。HTTP `GET /quality/status` 只读取该
artifact，不会触发 OpenD 刷新、飞书写入或重新计算；它使用独立
`PM_QUALITY_READ_TOKEN`。`/health=ok` 只表示进程可用，不表示持仓、现金或 NAV
可信。Linux 安装器可显式启用独立的 `portfolio-quality-refresh.timer`，默认每
15 分钟刷新一次；它和 holdings/NAV 写入 timer 相互独立。

`pm futu accounts` 只调用 OpenD 账户列表，不读取余额/持仓、不发飞书、不写
业务数据；空、不完整或重复账户列表会 fail closed。操作者核实 REAL 账户并完成
`lx`/`sy` 映射后，仍须先运行 `config doctor` 和同步 dry-run。

日净值记录：

```bash
# 手工单账户入口默认不覆盖；只有明确修订时才加 --overwrite
./pm nav record --account lx --write --confirm --json
./pm daily --account lx --write --confirm --json
./pm nav record --account lx --write --confirm --overwrite --json

# dry-run，默认取运行日前最近业务日
./pm daily-job --json

# 多账户真实写入
./pm daily-job --accounts lx,sy --write --confirm --json

# 先核对并同步富途现金、货币基金和证券持仓，再估值并写 NAV
./pm futu sync --account lx --write --confirm --json
./pm daily-job --account lx --write --confirm --json

# 手工指定 NAV 日期
./pm daily-job --accounts lx,sy --nav-date 2026-05-22 --write --confirm --json
```

持久后台富途刷新在成功写入并核验可信的股票/ETF 数量变化后，通过同一 Agent
发送简短回执；无变化、仅成本或 MMF 更新保持静默。回执复用 PM 的标题、类型、
状态和“持仓变化”字段；去重、重试及恢复边界见 [Runbook](docs/runbook.md)。

货基互转可用 `pm futu mmf-record` 录入 App 凭证。选择对应账户最近一次
已验证的富途同步快照，填写凭证 ID、申请日期、方向、原币金额、来源侧已扣金额和
目标侧已入账金额。默认预览，确认后用 `--confirm` 写入本地对账记录。
余额快照更新后，用新快照以及同一个凭证 ID 确认最新扣款、到账状态。

`pm futu mmf-reconcile` 按清算日读取 OpenD 基金申购、赎回流水。
预览查看候选流水，再用 `--flow-id` 明确选择归属于该凭证的记录并加上
`--confirm`。已核销金额同时受已入账金额约束。外部出入金仍通过
Cash Flow 管理。OpenD 的账户级在途汇总仅用于诊断。

有已扣未到账的逐笔确认金额时，带估值的 holdings 每账户汇总显示一行
「货基互转在途」。正式 NAV 用同一份余额快照及调整，飞书持仓无需新增行。
款项进入目标余额后，估值停止加回，OpenD 流水匹配后关闭对账。
启用共享目录的富途账户，历史 NAV 使用已封存的估值证据回放。
缺少对应日期的证据时，历史重建会拒绝，以免漏掉当时的在途金额。

同机部署时，PM 和 OM 将 `FUTU_MMF_FUNDING_DIR` 配置为相同的绝对路径。
该目录由两个服务的运行用户访问。PM 是唯一写入方。确认凭证或入账状态后，
使用 `pm futu mmf-publish --account <账户>` 预览，加 `--confirm`
原子发布到 `<目录>/<账户>.json` 并读回核对。确认凭证时，旧文件会先标记待核实。两边独立读取该文件。
配置后，文件缺失或快照不匹配会使相关资金结果待核实。
有活动互转时，早间任务的新同步快照需要重新确认。按新快照确认并发布后，
使用 `scripts/portfolio_scheduled_job.sh morning-resume` 续跑 NAV。
此入口保留刚确认的快照，仍通过正式 NAV 的快照门禁。

`pm futu sync` 真实写入完成后会通过飞书“刘看山”发送成功或失败回执；
dry-run 不发消息。回执、Agent 对话和全部 Base 读写都使用
`feishu.agent.app_id`、Agent systemd credential 和
`feishu.agent.open_id`。Listener 应用只接收 holdings/cash-flow 变更事件，
不拥有 Base 业务读写或消息发送权限。旧 `feishu.bitable.*` /
`feishu.conversation.*` / `feishu.receipt.*` / `OM_FEISHU_BOT_*` 只用于迁移识别，生产 secure
mode 不接受明文 Secret。通知失败会记录在返回值的 `receipt` 字段，不会覆盖
已经完成的 holdings 同步结果。富途分币种现金 `cn_cash/us_cash/hk_cash` 用带来源的 FX
折算后写回富途名下的 `CNY-CASH`。货币基金用 `fund_assets` 更新独立的 `CNY-MMF`。
两条记录分别回读，按各自金额计入 NAV。富途外部出入金和净值份额仍由 Cash Flow 流程
核验。

`nav.accounts` 是每日结算及业务影子对账的共享账户范围，未配置时为 `[lx, sy]`。
HB 保留持仓、交易、现金流和历史 NAV 查询及独立历史维护入口，不参与每日结算和业务影子对账。
显式传入范围外账户会在结算、同步或通知前拒绝；`include_disabled_accounts` 不绕过此范围。
省略账户时，daily-job 仅从当前持仓中发现范围内账户；结果的 `configured_accounts` 和
`complete_account_scope` 区分完整范围与单户结果。自定义部署应显式设置自己的 `nav.accounts`，
单户调用只能选择其中账户。

`daily-job` 是单账户和多账户的统一入口。未显式传 `--nav-date` 时，它会取运行日前最近业务日。只有带受支持 `details.finality`、明确 `status=final` 且日期匹配的同日记录才会幂等返回 `skipped_existing_nav`；旧记录、手工记录或 finality 不匹配会阻断为 `existing_nav_not_final`，不会因“行已存在”而误判完成。真实执行完成后会通过同一“刘看山”应用发送一条多账户 NAV 汇总回执；dry-run 不发送，通知失败不会覆盖 NAV 写入结果。

如果 daily-job 在估值完成后被 cash-flow gate 阻断，可在处理 blocker 后使用其
`valuation_ref` 重放；旧失败记录需先按两步 digest 确认生成历史证据。完整流程见
`docs/nav-valuation-evidence-replay.md`。

Cash Flow 主要入口是飞书多维表手工录入。系统只接受带 broker 的外部
`DEPOSIT/WITHDRAW`，scanner 只发现、不写 holding：

```bash
./pm cash-flow review --account lx --json
./pm cash-flow effects preview \
  --effect-id EFFECT_ID \
  --external-action apply_delta --json
./pm cash-flow effects confirm \
  --effect-id EFFECT_ID \
  --preview-hash PREVIEW_HASH \
  --external-action apply_delta \
  --confirm --json
```

非 Futu 出入金预览必须选择 `apply_delta`（当前 CASH 尚未计入）或
`already_reflected`（人工余额已经计入）。非 Futu 买卖、费用和结算导致的
Holdings 变化仍由人工维护，scanner 将当前值视为权威 baseline；Futu
仍以 OpenD 绝对现金观测为准。

发现回执区分 Cash Flow 与 Holdings 现金变动；已自动接受的现金基线显示
“已处理，无需操作”，真实待处理项仍提示 review。Holdings 事件监听可为明确
标记为境内基金（六位代码）或港股的非富途记录补齐空名称，仅接受市场与代码
匹配的腾讯名称证据。已有名称保留，证据缺失、歧义或查询失败转人工修复；普通
NAV/校验读取不触发补全。币种按有来源的离线代码目录校验；已审核的 HDK → HKD
拼写规则只提供待确认建议，必须显式确认当前 case 才能写回，不会随名称自动补全
一起修改。无效币种不能通过保留当前值解除 NAV 阻断。激活与验证见
[`docs/holdings-event-listener-runbook.md`](docs/holdings-event-listener-runbook.md)。

另有默认关闭的 Agent 单记录补名接口：先预览、再显式确认，仅允许已授权记录的
非富途港股空名称补全，不开放币种或任意字段改写，也不自动发送通知。启用、
鉴权和结果状态边界见 [Agent 单记录入口](docs/agent-holding-name-interface.md)。

确认 hash 绑定当前 Feishu fact、fresh holding 和全部目标；任一变化都要求重新
预览确认。正式 NAV 同时要求 generated FX fields 与 holding effects 完成。
完整操作和激活步骤见 `docs/cash-flow-effects-runbook.md`。
仅 `updated_at` 变化且原完成证据齐全时，新审计版本保留完成状态，不重复影响现金。
旧 pending 的恢复是单独的账户级精确计划维护操作，默认只读，不随扫描自动执行。

生产 installer 生成五组独立 timer：周一至周六 `08:10 Asia/Shanghai` 先核对
lx/sy 的富途账户现金、货币基金和证券持仓，再单次执行
`daily-job --accounts lx,sy`；周一至周五 `17:10` 重复富途核对但不
写 NAV；Cash Flow scanner 每 15 分钟运行一次；NAV 回执 dispatcher 每 5
分钟重试本地 outbox；独立的 `portfolio-sqlite-backup.timer` 默认每日 `03:30`
通过 `scripts/portfolio_scheduled_job.sh sqlite-backup` 生成一致恢复集热备
（需显式启用 `--enable-sqlite-backup-timer`）。完整 Futu 同步位于外层调度脚本，不属于 `daily-job`。

写入保护：

- 默认 `dry_run=true`
- 真实写入必须显式 `--write --confirm`
- 默认不覆盖同日已有 NAV
- NAV 日期为非交易日时默认跳过，可用 `--force-non-business-day` 明确覆盖

## 本地服务

```bash
python scripts/service.py start
python scripts/service.py status
curl http://127.0.0.1:8765/health
curl 'http://127.0.0.1:8765/accounts/overview?accounts=lx,alice'
curl -X POST http://127.0.0.1:8765/analysis/valuation-evidence \
  -H 'Content-Type: application/json' \
  -d '{"accounts":["lx"],"supplemental_codes":["NVDA"]}'
```

`./pm` 常用命令会优先访问本地服务；服务不可用时回退到 `PortfolioService` 本地直连。使用 `--no-service` 可强制直连，使用 `--require-service` 可禁止 fallback。Linux 上可用 `scripts/install.sh --apply --enable-api-service` 显式启用 `portfolio-management-api.service`；安装器只生成 loopback unit，不会自动启用。

HTTP 服务默认只绑定 `127.0.0.1` / `localhost` / `::1`。单进程 `scripts/serve.py` 强制禁用代理头改写（`proxy_headers=False`），`/api/v1/*`（含 `/api/v1/agent/*`）、legacy 别名、`/health`、`/quality/status`、`/nav/record`、`/daily-nav-job`、`/report/*` 与 `/internal/*` 均严格限定 loopback（非 loopback 固定返回 `403 LOOPBACK_ONLY_ROUTE`）。启用 `service.lynx_api.enabled: true` 并配置非通配私网/Tailscale `service.lynx_api.bind_host` 后，同一进程额外绑定第二个私网套接字，仅暴露 `/api/lynx/v1/*`，并强制校验 `service.lynx_api.allowed_cidrs` 与 Bearer Token（经 systemd encrypted credential `pm-lynx-api-token` 或 macOS Keychain 交付）。
`/analysis/valuation-evidence` 虽使用 POST 承载有界查询体，但不写持仓、NAV 或其他 portfolio 事实；它为同机 options-monitor 返回多账户非期权持仓、补充标的报价和显式 FX 证据。所有账户共享一个绝对 `price_timeout` deadline 和同一批去重行情/FX 快照；截止时返回 `success=true/status=partial` 及已完成证据，不会继续启动后续行情请求。
`holdings_scope=non_futu` 只返回非富途 Holdings 估值，并附完整原始 broker 清单供 OM 预检；报价与汇率可读取本地缓存或请求数据源，但不清理过期报价，也不写缓存或持仓索引。默认 `all` 保持原有调用口径和行情缓存刷新行为。

## 日报与发布

正式日报数据和 HTML 入口只有：

```bash
python scripts/publish_daily_report.py --account lx
# 如确实要随日报写 NAV：
python scripts/publish_daily_report.py --account lx --write-nav --confirm
```

它会优先调用服务端 `daily_report_bundle`，用同一个估值快照完成 NAV 预览、日报 payload 和 HTML 数据组装；默认仍会写 HTML 静态产物，但不会写 `nav_history`。只有显式传 `--write-nav --confirm` 才持久化 NAV，且仍默认拒绝覆盖同日记录。`scripts/generate_daily_report_html.py` 只是 renderer，不负责拉数据。

旧的日报公网域名已经失效。当前发布只保证生成本地静态产物：

- `reports/investment-daily-YYYY-MM-DD.html`
- `reports/latest.html`
- `<publish_root>/investment-daily-YYYY-MM-DD/index.html`

输出中的 `public_url` 固定为 `null`，`public_url_status=disabled`。

日报是可离线分享的单文件 HTML，展示账户、NAV 日期、快照时间和本次记录状态，
区分预览与已记录。估值提示在资产摘要之前，金额统一标注 CNY，未知值显示为
“—”；手机端保留持仓数量和券商信息，支持深色模式与打印。

## Linux 定时运行

生产部署建议把代码、配置和运行数据分开：

```text
/opt/portfolio-management/current
/etc/portfolio-management/config.yaml
/etc/portfolio-management/portfolio-management.env
/var/lib/portfolio-management/.data
/var/lib/portfolio-management/reports
```

用户安装使用 GitHub Release 的 `portfolio-management-X.Y.Z.tar.gz` 和
`SHA256SUMS`。运行包保留配置模板、运行时 schema、操作文档与安装/维护脚本，
不包含测试、开发/评审记录或软件发布工具。GitHub 自动生成的源码归档使用同一
白名单；开发请使用完整 Git checkout。

推荐使用 bootstrap installer。它默认下载最新稳定 Release 的运行包并校验
SHA-256，创建 `.venv`、安装依赖、生成稳定 `pm` launcher，再把 systemd/config
写入交给 Python 安装器。可用 `--ref vX.Y.Z` 固定版本；完整源码安装或已有 Git
部署须显式添加 `--source`，其默认 ref 为 `main`。安装器不会自动转换或清理已有
Git 部署。`--apply` 前必须先由操作者配置两份 encrypted credential；安装器只
检查名称和文件元数据，不接收或生成 Secret。

以下命令在解压后的运行包根目录执行；在 Git checkout 中执行时，给安装命令加上
`--source`。

```bash
sudo scripts/install.sh --apply
sudo systemctl start portfolio-feishu-preflight.service
sudo systemctl status portfolio-nav-daily.timer portfolio-futu-evening.timer \
  portfolio-cash-flow-scan.timer
```

首次运行不会自动启用 timer；确认配置后再显式启用：

```bash
sudo scripts/install.sh --apply --enable-timer

# 如需供同机 options-monitor Copilot 读取，再独立启用 loopback API
sudo scripts/install.sh --apply --enable-api-service

# 独立启用每 15 分钟质量 artifact 刷新
sudo scripts/install.sh --apply --enable-quality-timer
```

完整步骤见 `docs/deploy-linux.md`。安装器使用版本化的
`scripts/portfolio_scheduled_job.sh` 编排独立 `pm futu sync` 和
`pm daily-job`。正式富途账户 NAV 使用保存的早间同步证据，期权按对应市场
收盘价估值。

## 配置优先级

配置统一由 `src/config.py` 读取：

1. 命令行参数
2. 环境变量
3. `config.yaml`
4. 默认值

常用环境变量：

- `PORTFOLIO_CONFIG_FILE`
- `PORTFOLIO_SERVICE_URL`
- `PM_DATA_DIR`
- `PM_STORAGE_BACKEND`（对应 `storage.backend`，默认 `feishu`；支持 `feishu` / `sqlite`，纯空白值会显式报错）
- `PM_SQLITE_DB_PATH`（对应 `storage.sqlite.path`，未设置时默认 `<data.dir>/portfolio.sqlite3`）
- `PM_FEISHU_NOTIFICATIONS_ENABLED`（对应 `notifications.feishu.enabled`，`feishu` 后端默认 `true`，`sqlite` 后端默认 `false`；关闭后跳过飞书通知发送，但不移除 `feishu` 存储后端所需凭据；非法布尔值会显式报错并拒绝发送）
- `PM_LYNX_API_ENABLED` / `PM_LYNX_API_BIND_HOST` / `PM_LYNX_API_BIND_PORT` / `PM_LYNX_API_ALLOWED_CIDRS`（启用 `service.lynx_api.enabled` 时要求非通配的私网/Tailscale/loopback IP 与 1–65535 合法端口；Bearer Token 须通过 systemd encrypted credential `pm-lynx-api-token` 及可选 `pm-lynx-api-read-token` / 轮换备选凭据或 macOS Keychain 注入，不写入 YAML，也不保留空串/空列表占位键）
- `PM_BACKUP_ONLINE_QUIESCE_ENABLED`（对应 `service.backup_quiesce.enabled`，开启后允许 `pm storage backup --quiesce-mode online` 经 loopback `/internal/backup-quiesce/*` 协调在线一致热备）
- `PM_BACKUP_DIR` / `PM_BACKUP_QUIESCE_MODE` / `PM_BACKUP_TIMEOUT`（`scripts/portfolio_scheduled_job.sh sqlite-backup` 输出根目录、静默模式 `online|maintenance` 与锁超时秒数）
- `PM_REPORTS_DIR`
- `FUTU_OPEND_HOST` / `FUTU_OPEND_PORT`（NAV 交易日历查询）
- `FEISHU_AGENT_APP_ID`
- `FEISHU_AGENT_OPEN_ID`
- `FEISHU_LISTENER_APP_ID`
- `FEISHU_APP_TOKEN`

> **SQLite 主库与一致恢复集运维边界**：`storage.backend: sqlite` 以本地 WAL SQLite（`portfolio.sqlite3`）作为业务真源，单事务原子写入 `nav_history` 与 `holdings_snapshot`，且**普通启动与 `create_storage()` 不会静默建库**（缺库或结构漂移会显式报错拒绝）。
>
> - **冷启动建账**：先在配置中设定一致的 `cash_flow.effects.cutover_date`，再在无遗留账务队列/证据的空目录执行 `./pm storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm`，一次性创建权限 `0600` 的三库（`portfolio.sqlite3`、`cash_flow_effects.sqlite3`、`pm_operation_state.sqlite3`，`write_seq=0`）。
> - **只读导出**：`./pm storage export-readonly --out <file>.sqlite3 --json` 仅产出只读分析或新环境冷导入快照与 `.sha256`，禁止直接替换已有运行目录续写。
> - **一致恢复集热备**：`./pm storage backup --mode consistent-recovery --out <empty_dir> --quiesce-mode <maintenance|online> --timeout 30 --json` 持有 `${PM_DATA_DIR}/locks/host-quiesce.lock` `LOCK_EX` 同步采集三库、证据目录、补偿日志及外置 `FUTU_MMF_FUNDING_DIR` 清单并写 `manifest.json`；`maintenance` 模式用于停服务维护窗与迁移切库，`online` 模式通过 loopback `/internal/backup-quiesce/*` 协调短窗静默（需显式开启 `service.backup_quiesce.enabled: true`，未开启时显式以 `ONLINE_QUIESCE_NOT_ENABLED` 拒绝）。
> - **空目录恢复验收**：`./pm storage restore --from <dir> --target-data-dir <empty_dir> [--expected-manifest-sha256 <sha>] --json` 默认 `--verify-only`，加 `--apply --confirm` 恢复到空目录并清除旧 `quality/status.v1.json`，恢复后须执行 `./pm quality refresh --json`。
> - **飞书迁移与对账**：使用 `./pm storage audit-feishu`、`import-feishu`、`parity-check`、`cutover-baseline`、`verify-t0`、`diff-baseline`（或独立入口 `scripts/migrate_feishu_to_sqlite.py`），完整步骤与 T0/T1 边界见 `docs/migrations.md`。
> - **飞书专用入口**：飞书多维表专用入口（事件监听、持仓变更监控、多维表架构迁移）在 `sqlite` 模式下显式以 `FEISHU_BACKEND_REQUIRED` 拒绝。

## 代码边界

```text
src/
├── service/              # HTTP (OM V1 + Lynx V1)、鉴权/隔离与 PortfolioService 应用边界
├── app/                  # 账户、合并账簿、现金、手工持仓、估值、NAV、日报 payload 等编排服务
├── domain/               # NAV 公式、80 位 Decimal 组聚合、券商策略、收益/风险、报告投影等纯计算
├── pricing/              # 行情服务、provider、缓存策略、汇率
├── storage/              # 存储协议与工厂（PortfolioStorageProtocol / create_storage）及 sqlite/ 主库引擎
├── feishu/               # Feishu 表级 repository 和薄 mixin
├── maintenance/          # nav_history repair/backfill、SQLite 迁移、service_units、release_upgrade
├── portfolio.py          # 兼容 facade，委托 app/domain
├── price_fetcher.py      # 兼容 facade，委托 pricing
└── feishu_storage.py     # FeishuStorage 门面（实现 PortfolioStorageProtocol）
```

新业务优先进入 `src/service/application.py` 和 `src/app/*`；纯计算进入 `src/domain/*`；行情源进入 `src/pricing/providers/*`。不要把新业务继续塞进 `skill_api.py`、`PortfolioManager` 或 `PriceFetcher`。

## 验证

```bash
python3 -m pytest tests -q
python3 -m scripts.export_om_openapi --check
python3 -m scripts.export_lynx_openapi --check
git diff --check
python3 -X pycache_prefix=/tmp/pm_pycache -m compileall src skill_api.py scripts/pm.py scripts/publish_daily_report.py
```

## 文档

- 开发流程：[AGENTS.md](AGENTS.md)；产品约束：[docs/product.md](docs/product.md)；开发经验：[LESSONS.md](LESSONS.md)
- `docs/INDEX.md`：项目地图
- `docs/runbook.md`：日常运维和排障
- `docs/service.md`：HTTP/service API
- `docs/deploy-linux.md`：Linux 安装和 systemd timer
- `docs/schema.md`：飞书多维表字段
- `docs/dependency-graph.md`：依赖方向图

## License

MIT
