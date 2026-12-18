# Service API

The local HTTP service is the primary programmatic boundary. It delegates all
product behavior to `src/service/application.py`.

`skill_api.py` is not a service dependency; it is a compatibility adapter for
older Python/Skill callers.

## Run

```bash
pm config doctor --json
python scripts/service.py start
python scripts/service.py status
python scripts/service.py stop
curl http://127.0.0.1:8765/health
```

Default URL: `http://127.0.0.1:8765`.

## Local holdings change observation

`pm holdings changes init/scan/status` are local workflow commands and add no
public HTTP/OM contract. Observation uses a strict fresh Agent read, a shared
target lock and OperationStateStore for baselines/cases/receipts. Both listener
entrypoints can run its opt-in worker; HTTP API startup does not enable it.
Manual scans do not settle background generations or update background health.
See the [operation contract](holdings-event-listener-runbook.md#non-futu-holdings-change-monitor).

## Capital bridge facts

The read-only capital facts endpoint exposes deterministic MTD/YTD inputs for
same-host consumers such as options-monitor:

```bash
curl 'http://127.0.0.1:8765/analysis/capital-facts?account=lx&period=mtd&as_of_month=2026-06'
curl 'http://127.0.0.1:8765/analysis/capital-facts?account=lx&period=ytd&as_of_month=2026-06'
```

`as_of_month` is required. MTD uses the last NAV in the previous calendar month
as its strict opening anchor; YTD uses the last NAV in the previous calendar
year. External cash flow is summed only through the actual ending NAV date.
Missing strict anchors are returned as `status=unavailable`, not silently
replaced by the first NAV inside the requested period.
Each capital-facts request reads canonical NAV history afresh for that account,
so a long-lived service observes writes from another process. Source read errors
are surfaced rather than serving the previously cached NAV as current evidence.
This adds source I/O; it does not change the calendar anchors or amount formulas.

Full-report `top_holdings` retains missing market values as `null`, including
merged rows with any unpriced component. Their weights are also `null`; weights
require a positive total. A known zero amount remains zero. The existing flexible
row schema is unchanged; consumers must preserve nullable valuation evidence
rather than display it as a known zero.

The primary listener (`127.0.0.1:8765`) is unauthenticated and loopback-only.
`scripts/serve.py` enforces `proxy_headers=False` and `forwarded_allow_ips=[]`,
so `X-Forwarded-For`, `X-Real-IP`, `Forwarded`, and `FORWARDED_ALLOW_IPS` can
never spoof client IPs. Every non-Lynx route (`/api/v1/*` including
`/api/v1/agent/*`, legacy aliases, `/health`, `/quality/status`, `/nav/record`,
`/daily-nav-job`, `/report/*`, and `/internal/*`) unconditionally rejects
non-loopback sockets or non-loopback TCP peers with `403 LOOPBACK_ONLY_ROUTE`,
regardless of legacy `--allow-remote` / `PORTFOLIO_SERVICE_ALLOW_REMOTE`.

To expose `/api/lynx/v1/*` over a private encrypted network (such as Tailscale
WireGuard), enable `service.lynx_api.enabled: true` and set a private/Tailscale
`service.lynx_api.bind_host` (and optional `service.lynx_api.bind_port`, default
`8766`). `scripts/serve.py` binds both the loopback socket and the private Lynx
socket inside the same Uvicorn process (`uvicorn.Server.serve(sockets=[...])`)
so there is only one `lifespan` and one `FutuRefreshWorker`.


For a long-running Linux loopback service, render and explicitly enable the
systemd unit:

```bash
sudo scripts/install.sh --apply --enable-api-service
systemctl status portfolio-management-api.service
```

The generated unit runs `scripts/serve.py --host 127.0.0.1 --port 8765`, restarts
on failure, and is independent from the NAV/Futu timers. It never adds
`--allow-remote`; this is the supported boundary for a same-host
options-monitor Copilot reader. When enabling the optional Lynx API on Linux,
pass `--enable-lynx-api` to `scripts/install_linux.py` (or configure
`service.lynx_api.enabled: true` in `config.yaml`) so the unit loads encrypted
credential `pm-lynx-api-token` (plus optional rotation/read credentials).

Config keys:

- `service.host` / `PORTFOLIO_SERVICE_HOST`
- `service.port` / `PORTFOLIO_SERVICE_PORT`
- `service.url` / `PORTFOLIO_SERVICE_URL`
- `service.backup_quiesce.enabled` / `PM_BACKUP_ONLINE_QUIESCE_ENABLED`
- `service.lynx_api.enabled` / `PM_LYNX_API_ENABLED`
- `service.lynx_api.bind_host` / `PM_LYNX_API_BIND_HOST`
- `service.lynx_api.bind_port` / `PM_LYNX_API_BIND_PORT`
- `service.lynx_api.allowed_cidrs` / `PM_LYNX_API_ALLOWED_CIDRS` (default: `127.0.0.1/32`, `::1/128`, `100.64.0.0/10`)

## Lynx API (`/api/lynx/v1/*`)

The Lynx contract is versioned separately from OM V1:

- OpenAPI artifact: `contracts/lynx-api/v1.openapi.json` (verified by
  `python -m scripts.export_lynx_openapi --check`).
- OM V1 contract (`contracts/om-api/v1.openapi.json`, verified by
  `python -m scripts.export_om_openapi --check`) remains unchanged across all
  13 `/api/v1/*` routes with zero added fields.
- Response headers: `X-PM-Lynx-API-Version: portfolio.lynx.v1` and
  `Cache-Control: no-store`.
- Authentication: CIDR allowlist check (`403 REMOTE_CIDR_DENIED`) followed by
  constant-time (`hmac.compare_digest`) Bearer token validation via systemd
  encrypted credentials (`pm-lynx-api-token`, optional
  `pm-lynx-api-secondary-token`, `pm-lynx-api-read-token`,
  `pm-lynx-api-read-secondary-token`) or macOS Keychain.

Route categories and side-effect boundaries:

1. **Read-only routes (`read` scope, zero writes across all 3 DBs and JSONL)**:
   - `GET /api/lynx/v1/health`
   - `GET /api/lynx/v1/accounts`
   - `GET /api/lynx/v1/accounts/{account_id}/overview`
   - `GET /api/lynx/v1/accounts/{account_id}/nav`
   - `GET /api/lynx/v1/accounts/{account_id}/distribution`
   - `GET /api/lynx/v1/accounts/{account_id}/holdings`
   - `GET /api/lynx/v1/groups`
   - `GET /api/lynx/v1/groups/{group_id}/overview`
   - `POST /api/lynx/v1/groups/adhoc/overview` (`read` scope, read-only ad-hoc
     80-digit `Decimal` aggregation; always returns `composite_nav_supported: false`)
   - `GET /api/lynx/v1/cash-flows`
   - `GET /api/lynx/v1/cash-flows/effects`
   - `GET /api/lynx/v1/status/sync-and-gaps`
2. **Standard financial fact writes (`write` scope; default `dry_run=true, confirm=false`; zero writes unless `dry_run=false` and `confirm=true`)**:
   - `POST /api/lynx/v1/accounts/{account_id}/holdings`
   - `PATCH /api/lynx/v1/holdings/{record_id}`
   - `POST /api/lynx/v1/accounts/{account_id}/holdings/batch-snapshot`
   - `POST /api/lynx/v1/cash-flows` (managed Futu accounts accept canonical
     `"富途"` to enter the posting-voucher flow; non-canonical Futu aliases
     fail with `422 NON_CANONICAL_FUTU_BROKER`)
   - `POST /api/lynx/v1/cash-flows/{record_id}/fx-confirm`
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/recover` (SQLite
     receipt-protocol `cash_flow` `applying` recovery only; `dry_run=true` is
     strictly read-only across all three branches)
   - `POST /api/lynx/v1/accounts/{account_id}/futu-sync`
3. **Bounded workflow transitions (`write` scope)**:
   - `POST /api/lynx/v1/cash-flows/{record_id}/discover` (writes workflow scan
     state in `cash_flow_effects.sqlite3` only)
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/preview` (checks state
     first; writes preview state and issues `preview_hash` in
     `cash_flow_effects.sqlite3` only)
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/confirm` (requires
     `confirm=true` + `preview_hash` + required `futu_posting`/`external_action`)
4. **Non-financial metadata routes (`write` scope; writes `accounts`/`account_groups`/`account_group_members`/`holding_audit_log` only)**:
   - `POST /api/lynx/v1/accounts`, `PATCH /api/lynx/v1/accounts/{account_id}`
     (archiving requires `confirm=true`)
   - `POST /api/lynx/v1/groups`, `PATCH /api/lynx/v1/groups/{group_id}`,
     `DELETE /api/lynx/v1/groups/{group_id}` (requires `confirm=true`; deletes
     group mapping only)

## Online Backup Quiesce Barrier (`/internal/backup-quiesce/*`)

Loopback-only internal coordination endpoints used by
`pm storage backup --mode consistent-recovery --quiesce-mode online` when
`service.backup_quiesce.enabled: true`:

- `GET /internal/backup-quiesce/status`
- `POST /internal/backup-quiesce/acquire` (bounded TTL lease; pauses new
  `FutuRefreshWorker` claims and rejects new HTTP writes / durable refresh
  admissions with `503 SERVICE_BACKUP_QUIESCING`)
- `POST /internal/backup-quiesce/release`

While the online quiesce lease is active, `backup_consistent_recovery` acquires
`${PM_DATA_DIR}/locks/host-quiesce.lock` `LOCK_EX` across all writers before
taking same-point SQLite online backups and evidence copies.

## Read Endpoints

- `GET /health`
- `GET /accounts?include_default=true`
- `GET /accounts/overview?accounts=alice,bob&price_timeout=30`
- `GET /holdings?account=alice&include_cash=true&include_price=false`
- `GET /cash?account=alice`
- `GET /nav?account=alice&days=30`
- `GET /distribution?account=alice`
- `GET /distribution?accounts=lx,sy&group_cash=true` merges rows with the same asset code and collapses cash/MMF into one `现金及等价物` row; `group_cash=true` implies asset-level distribution.
- `GET /report/full?account=alice&price_timeout=30`
- `GET /report/{daily|monthly|yearly}?account=alice&price_timeout=30`
- `POST /analysis/valuation-evidence` is a bounded query body for one multi-account valuation snapshot. It accepts `accounts`, optional `supplemental_codes`, `price_timeout`, and `holdings_scope`; returns holdings plus native/CNY quote and explicit FX provenance as `portfolio.valuation_evidence.v1`.

The valuation-evidence endpoint uses POST only to avoid an unbounded query
string when many supplemental underlyings are requested. It does not write
holdings, NAV, or other portfolio facts, shares successful quotes within the
request, and keeps missing or stale quotes explicit as `partial`. All requested
accounts share one absolute monotonic `price_timeout` deadline across account
discovery, holdings reads, authentication, rate limiting, pagination, quotes and
FX, with one deduplicated quote/FX snapshot. Deadline-bound Feishu reads disable
transport retries; 429 backoffs run only when they fit in the remaining budget.
Connect/read timeouts share that budget, including token refresh and lock waits.
This is cooperative timeout control, not a hard cancellation guarantee for DNS
or a continuously trickling response body.

When the deadline is reached, PM stops starting further remote work and
returns completed holdings and quotes with `success=true`, `status=partial`, and
per-account status/warnings identifying the failed stage. Late or incomplete
holdings pages are discarded and never replace complete caches. A network
timeout before the deadline is a source failure, not proof that the total
deadline elapsed. In `all` scope, failed account discovery returns
`PM_SERVICE_UNAVAILABLE`; incomplete discovery cannot prove an account unknown.
Only complete discovery can reject missing accounts as `INPUT_ERROR`.
Calls without a deadline retain their existing retry behavior.
The default `all` scope keeps normal pricing
cache refresh behavior. `non_futu` includes only non-Futu Holdings, rejects
supplemental codes, reads account-scoped Feishu rows, and does not write or
clean local quote, FX, or holdings-index caches:

```bash
curl -X POST http://127.0.0.1:8765/analysis/valuation-evidence \
  -H 'Content-Type: application/json' \
  -d '{"accounts":["lx","sy"],"holdings_scope":"non_futu","price_timeout":30}'
```

## Write Endpoints

- `POST /futu/holdings/sync`
- `POST /api/v1/futu/holdings/durable-refresh-requests`
- `POST /api/v1/futu/holdings/refresh-requests` (legacy)
- `POST /nav/record`
- `POST /report/daily-bundle`
- `POST /daily-nav-job`

Writes are dry-run by default. A real write requires `dry_run=false` and
`confirm=true`. If a write POST loses its response, the result is reported as unknown and the
CLI does not automatically replay it through the direct backend. Inspect state before retrying;
use `--no-service` only when intentionally bypassing the service.

The durable refresh endpoint is reserved for OM's post-trade handoff. It accepts
only an explicit lowercase `account` with a configured Futu profile and an opaque
`request_id`; profile validation performs no provider I/O. SQLite admission in
`OperationStateStore` commits before 202. The `(account, request_id)` key absorbs
concurrent duplicates and completed requests without starting another sync.
Input/profile errors return 400/422; admission storage failure returns 503.

The HTTP lifespan runs one serial worker under a process lock bound to the
operation DB directory. Pending and interrupted running requests recover without
another POST. Each iteration recovers residual running state only while owning
that lock and after the previous synchronous sync has ended. A fresh broker and
Feishu full sync runs through `refresh_futu_holdings`, with no user receipt;
only `success=True` is completed. False results/exceptions stay pending with
1/5/15/60-minute bounded backoff. Settlement/reset storage failures are caught,
retried with stop-aware polling, and recovered in the same live worker.
Graceful shutdown stops new claims and waits for the actual sync to end before
releasing ownership. Another HTTP process waits for ownership without overlap.

A 202 proves durable admission, not sync completion or exactly-once external
writes. If sync succeeds but local settlement fails, recovery may repeat a fresh
full sync; it never replays saved deltas. The legacy `refresh-requests` endpoint
retains its non-durable background-task behavior and must not receive replayable
handoffs. Deploy the receiver first under separate deployment authorization;
OM keeps requests pending on an older receiver's 404 with no legacy fallback.
Historical OM attempted-only records remain uncertain and are not replayed.

## Futu Holdings Sync

Request:

```json
{
  "account": "lx",
  "dry_run": true,
  "confirm": false,
  "allow_empty_stock_snapshot": false
}
```

This independently observes authoritative per-currency CASH, synchronizes MMF,
and synchronizes Futu LONG STOCK/ETF quantity and `average_cost`. CASH is never
written or value-reconciled here: `cn_cash/us_cash/hk_cash` remain source
evidence, while PM stores one CNY-denominated aggregate `CNY-CASH` holding.
Futu observations do not create per-currency holdings or CASH Effects. The
adapter never uses Futu's deprecated aggregate `cash`, `diluted_cost`, or
deprecated `cost_price`. Real MMF/stock writes require
`dry_run=false` and `confirm=true`. An empty eligible stock snapshot is blocked
while existing Futu stocks are non-zero; the override also requires
`confirm=true`.

Manual real writes send a Feishu receipt through the
configured “刘看山” app and add a `receipt` object to the response. Dry-runs
return `receipt.status=skipped`. Delivery failure is reported as
`receipt.status=failed` without changing the holdings sync `success` value.
The canonical receipt identity is `feishu.agent.app_id` plus
`feishu.agent.open_id`; Linux services receive its App Secret only from the
`pm-feishu-agent-app-secret` systemd credential. The same Agent identity owns
all Base reads/writes. `feishu.listener.*` is reserved for holdings/cash-flow
subscription and long-connection ingress and never supplies receipt or Base
worker authority. Old `feishu.bitable.*`, `feishu.conversation.*`,
`feishu.receipt.*`, and `OM_FEISHU_BOT_*` inputs are migration evidence only;
the installer reports key names and imports no values.

Every full holdings sync is serialized per account from the Futu snapshot read
through sync-evidence persistence. Receipt delivery happens after that lock is
released.

Run this endpoint or `pm futu sync` before `daily-nav-job`. Keeping the commands independent ensures holdings still refresh when NAV recording skips an existing date. Production ordering is owned by `scripts/portfolio_scheduled_job.sh`, not by `DailyNavJobService`.

## NAV Record

Request:

```json
{
  "account": "alice",
  "nav_date": "2026-05-22",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": false,
  "use_bulk_persist": false,
  "run_id": "optional-operator-run-id"
}
```

Use this for a single account NAV write. `overwrite_existing` defaults to `false` across HTTP, client, application, skill compatibility, portfolio, storage, and CLI layers; set it to `true` only for a deliberate correction. For scheduled production work prefer `daily-nav-job`. A real multi-account job first persists one Feishu receipt in the local outbox, attempts immediate delivery, and reports whether it was sent, queued for retry, or unknown. Dry-run returns `receipt.status=skipped`. Unknown delivery is held for inspection and is excluded from automatic dispatch.

## Daily NAV Job

Request:

```json
{
  "accounts": ["alice", "bob"],
  "nav_date": "auto",
  "run_date": "2026-05-25",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": false,
  "sync_futu_cash_mmf": false,
  "sync_futu_dry_run": null,
  "force_non_business_day": false,
  "run_id": "optional-operator-run-id"
}
```

Behavior:

1. Resolve `nav_date`. `auto` means the most recent CN/HK/US trading day before
   `run_date`.
2. Query Futu OpenD's CN, HK, and US trading calendars. Any open market makes
   the NAV date eligible; skip only when all three are closed, unless
   `force_non_business_day=true`. An unavailable calendar blocks the job.
3. Resolve accounts from the request or current holdings.
4. Block duplicate `nav_history` account/date records.
5. For one existing row, return `recovery_required` when snapshot recovery is unresolved; return `skipped_existing_nav` only for a supported, explicit finality contract matching the NAV date; otherwise block with `existing_nav_not_final`.
6. Block pending generated-field reconciliation in manual `cash_flow` rows.
7. Run a fresh Cash Flow effect scan and block unresolved holding effects plus
   any historical broker reconciliation effects for every affected account;
   Futu sync no longer creates new broker reconciliation effects.
8. Build one priced snapshot per account and write NAV. The embedded Futu path
   observes CASH and synchronizes MMF; full holdings sync is a separate endpoint.

Top-level response includes:

- `success`
- `status`
- `date`
- `run_id`
- `calendar`
- `accounts`
- `items`
- `summary`
- `receipt` (consolidated Feishu receipt for real jobs; delivery failure does not change top-level `success`)

## Daily Report Bundle

Request:

```json
{
  "account": "alice",
  "nav_date": "2026-05-22",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": true,
  "sync_futu_cash_mmf": false,
  "sync_futu_dry_run": null,
  "use_bulk_persist": false,
  "run_id": "optional-operator-run-id"
}
```

The bundle is one service call instead of a client-side chain of
`/nav/record`, `/report/daily`, and `/nav`. It must reuse one priced snapshot
for NAV recording, report payload, and recent NAV output.
The HTTP bundle omits the internal `snapshot.normalized_valuation` object,
which carries an in-process write capability. The direct Python service retains
that object; the HTTP response keeps the serializable valuation, holdings, NAV
and report fields consumed by the CLI and HTML publisher.

Internal boundaries:

- `FutuBalanceSyncService`: Futu per-currency CASH observation plus MMF and
  stock/ETF quantity + average-cost sync; CASH is not compared with the PM
  aggregate holding.
- `CashFlowEffectService`: discovery, preview hashing, explicit multi-target
  CASH confirmation, direct-edit detection, compensation, and NAV gate.
- `AccountNavRecorderService`: priced snapshot and NAV write; its embedded
  Futu path observes CASH and synchronizes MMF.
- `DailyReportPayloadService`: report/distribution/recent-NAV payload from the
  existing snapshot and NAV fact.
- `DailyAccountNavService`: response-shape orchestrator for the two services.

`daily_report_bundle` is also dry-run by default and requires `dry_run=false`
plus `confirm=true` for real NAV writes. Its overwrite default is `false`. The HTML
publisher remains artifact-writing by default while sending `dry_run=true`,
`confirm=false`; only `--write-nav --confirm` enables NAV persistence.

## Service Facade Map

- `PortfolioService.list_accounts()` -> `AccountService.list_accounts()`
- `PortfolioService.multi_account_overview()` -> `AccountService.multi_account_overview()`
- `PortfolioService.record_nav()` -> `AccountNavRecorderService.record()`
- `PortfolioService.init_nav_history()` -> `NavInitializationService.init_nav_history()`
- `PortfolioService.get_nav()` -> direct `nav_history` read + shared NAV payload formatting
- `PortfolioService.get_holdings()` -> `PortfolioReadService.get_holdings()`
- `PortfolioService.get_cash()` -> `CashService.get_cash()`
- `PortfolioService.get_distribution()` -> `PortfolioReadService.get_distribution()`
- `PortfolioService.full_report()` -> `ReportQueryService.full_report()`
- `PortfolioService.generate_report()` -> `ReportGenerationService.generate_report()`
- `PortfolioService.daily_report_bundle()` -> `DailyAccountNavService.run()`
- `PortfolioService.daily_nav_job()` -> `DailyNavJobService.run()`

The read-only daily report and the daily NAV bundle use the same daily report
projection. Each supplies its own NAV and valuation facts. The bundle keeps its
existing return breakdown and run ID.

The Python compatibility method `repair_nav_history_metrics` previews audit
candidates. Historical corrections must use `scripts/nav_history_repair.py`,
which verifies the repair plan, checks the current record and reads back each
update. The compatibility method rejects `dry_run=False` and points callers to
the maintenance CLI.

Daily NAV receipt dispatch keeps expired sends with uncertain delivery in
`unknown` for manual reconciliation. A claim that expired before sending can
be retried. Python compatibility callers of `daily_nav_job` continue to run the
same task without dispatching a receipt.

## NAV Mutation Serialization

All public `nav_history` mutation methods use one same-host repository lock: single
and bulk full-row writes, derived/details patches, and delete. For a single write,
the remote existence check and create/update decision remain inside the same lock.
This prevents same-host TOCTOU duplicate creates; cross-host uniqueness still
requires an infrastructure-level constraint.

## Client Rules

- `scripts/pm.py` should prefer the local service and fall back to
  `PortfolioService` directly.
- `scripts/publish_daily_report.py` should prefer
  `PortfolioServiceClient.daily_report_bundle()` and fall back to the
  application service only for local recovery.
- New product behavior should enter `PortfolioService` and then be exposed by
  HTTP/CLI. Do not add service behavior to `skill_api.py`.

### Daily NAV business scope

`nav.accounts` (default `[lx, sy]`) applies to CLI, HTTP `/daily-nav-job`, direct
service jobs and valuation replay. An explicit out-of-scope selection returns
`NAV_ACCOUNT_SCOPE_REJECTED` at the receipt-facing service boundary (the internal
job raises `ValueError`) before synchronization, writes or notifications. The
`include_disabled_accounts` flag only affects registered disabled accounts within
this business scope. Ordinary account/history read APIs remain unfiltered.
