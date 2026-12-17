# Architecture

The project is now a CLI + local-service portfolio product. The service and app
layers own product behavior; `skill_api.py` remains a compatibility adapter for older Python callers.

## Current Shape

```mermaid
flowchart TB
    subgraph Operators["Operators / Automation"]
        Human["Human"]
        Scheduler["systemd / cron"]
        Agent["legacy Skill caller"]
    end

    subgraph Entry["Entrypoints"]
        CLI["./pm / scripts/pm.py<br/>CLI product surface"]
        ServiceRunner["scripts/service.py<br/>local service process"]
        Publisher["scripts/publish_daily_report.py<br/>daily report publisher"]
        SkillAPI["skill_api.py<br/>compatibility Python API"]
    end

    subgraph Service["Service Boundary"]
        ServiceClient["src/service/client.py"]
        HTTP["src/service/http.py + lynx_http.py + auth.py<br/>loopback /api/v1/* + private /api/lynx/v1/*"]
        AppFacade["src/service/application.py<br/>PortfolioService"]
    end

    subgraph App["Application Layer"]
        Account["account_service.py"]
        AccountGroups["account_group_service.py / manual_holding_service.py<br/>cash_flow_api_service.py / sync_status_service.py"]
        Read["portfolio_read_service.py"]
        DailyJob["daily_nav_job_service.py"]
        AccountNav["account_nav_recorder_service.py"]
        InitNav["nav_initialization_service.py"]
        ReportPayload["daily_report_payload_service.py"]
        ReportQuery["report_query_service.py"]
        FutuSync["futu_balance_sync_service.py"]
        FutuReceipt["futu_sync_receipt_service.py"]
        CashFlow["cash_flow_effect_service.py"]
        CashFlowReceipt["cash_flow_effect_receipt_service.py"]
    end

    subgraph Domain["Domain Layer"]
        NavCalc["nav_calculator.py"]
        Performance["domain/nav/performance.py"]
        HoldingsProjection["domain/report/holdings_projection.py"]
        GroupAgg["domain/group_aggregation.py (80-digit Decimal)<br/>domain/broker_policy.py (NFKC policy)"]
        Payload["payload_normalizer.py"]
        Models["models.py / snapshot_models.py"]
    end

    subgraph Pricing["Pricing"]
        PriceFetcher["price_fetcher.py<br/>compat facade"]
        PriceService["pricing/service.py"]
        Providers["pricing/providers/*"]
        Fx["pricing/fx.py"]
        CachePolicy["pricing/cache.py"]
    end

    subgraph Storage["Storage"]
        StorageFactory["storage/{protocol,factory}.py<br/>PortfolioStorageProtocol + create_storage()"]
        SqliteStorage["storage/sqlite/*<br/>portfolio.sqlite3 (WAL primary DB)"]
        FeishuStorage["feishu_storage.py"]
        Repos["feishu/repositories/*"]
        FeishuClient["feishu_client.py"]
        LocalCache["local_cache.py / .data"]
        CashFlowStore["cash_flow_effects.sqlite3 & pm_operation_state.sqlite3<br/>technical workflow state"]
        QuiesceLock["locks/host-quiesce.lock<br/>LOCK_SH writers / LOCK_EX consistent-recovery"]
    end

    subgraph External["External"]
        Feishu["Feishu Bitable"]
        Quotes["Tencent / Finnhub / Sina US / East Money / FX"]
        Reports["reports/ + publish_root"]
    end

    Human --> CLI
    Scheduler --> CLI
    Scheduler --> Publisher
    Agent --> SkillAPI

    CLI --> ServiceClient
    CLI -.direct fallback.-> AppFacade
    Publisher --> ServiceClient
    Publisher -.direct fallback.-> AppFacade
    ServiceRunner --> HTTP
    ServiceClient --> HTTP
    HTTP --> AppFacade
    SkillAPI --> AppFacade

    AppFacade --> Account
    AppFacade --> Read
    AppFacade --> DailyJob
    AppFacade --> AccountNav
    AppFacade --> InitNav
    AppFacade --> ReportPayload
    AppFacade --> ReportQuery
    AppFacade --> FutuSync
    AppFacade --> FutuReceipt
    AppFacade --> StorageFactory
    StorageFactory --> SqliteStorage
    StorageFactory --> FeishuStorage
    SqliteStorage --> QuiesceLock
    CashFlowStore --> QuiesceLock
    CLI --> CashFlow

    DailyJob --> AccountNav
    DailyJob -.Futu cash and holdings sync.-> FutuSync
    AccountNav --> Read
    AccountNav --> CashFlow
    AccountNav --> FeishuStorage
    FutuSync --> CashFlow
    CashFlow --> FeishuStorage
    CashFlow --> CashFlowStore
    CashFlow --> CashFlowReceipt
    ReportPayload --> ReportQuery
    ReportQuery --> Performance
    ReportQuery --> HoldingsProjection
    App --> Domain

    Read --> PriceFetcher
    PriceFetcher --> PriceService
    PriceService --> Providers
    PriceService --> CachePolicy
    PriceService --> Fx
    Providers --> Quotes
    Fx --> Quotes

    FeishuStorage --> Repos
    FutuReceipt --> FeishuClient
    CashFlowReceipt --> FeishuClient
    Repos --> FeishuClient
    Repos --> LocalCache
    FeishuClient --> Feishu
    Publisher --> Reports
```

## Ownership Rules

- New product behavior enters through `src/service/application.py`.
- Multi-step workflows live in `src/app/*`.
- Pure calculations live in `src/domain/*`.
- Quote-source code lives in `src/pricing/*`.
- Feishu table-specific read/write code lives in `src/feishu/repositories/*`.
- `skill_api.py` must stay a thin compatibility adapter.
- `PortfolioManager` and `PriceFetcher` are compatibility facades, not places
  for new orchestration.

## Core Daily NAV Workflow

`DailyNavJobService` is the canonical scheduled workflow.

1. Resolve NAV date. If omitted, use the most recent CN/HK/US trading day before the
   run date.
2. Use Futu OpenD's CN/HK/US calendars; skip only when all three markets are closed.
3. Resolve target accounts from CLI input or current holdings.
4. Audit duplicate `nav_history` account/date rows and block writes if found.
5. Reconcile-check manual `cash_flow` rows and block writes if generated fields
   are pending.
6. Scan Cash Flow effects and block every unresolved affected account.
7. Build one priced valuation snapshot per account.
8. Record NAV and then persist `holdings_snapshot`.
9. Return per-account status and summary.
10. `PortfolioService` persists one consolidated NAV receipt before immediate
    delivery; the independent dispatcher retries failed delivery.

Production Futu accounts run `pm futu sync` as an independent step before
`daily-job`. The sync reconciles aggregate account cash, the independent MMF
holding, stocks, ETFs and options even when NAV recording later skips an
existing date. Formal NAV consumes the verified morning holdings capture.

## Report Boundaries

- `FutuBalanceSyncService` owns the mapped broker's aggregate cash, independent
  MMF balance and broker positions. Cash Flow confirms external transfers
  separately for NAV share accounting.
- `PortfolioService` serializes each account's complete full Futu sync from
  broker observation through evidence persistence. Its durable OM refresh endpoint
  commits `(account, request_id)` admission to `OperationStateStore` before 202.
  `FutuRefreshWorker` owns a DB-root lifetime process lock, serial fresh-state
  sync, restart recovery and bounded retry. New verified quantity changes enqueue
  compact Agent receipts atomically with inbox completion in the existing operation
  outbox. Unchanged/cost/MMF-only refreshes stay silent. Settlement DB failure
  retries the frozen result in the same worker without repeating the sync;
  shutdown joins that sync before releasing ownership. Completed duplicates are
  absorbing. The legacy refresh endpoint remains non-durable. Acceptance is
  neither synchronization proof nor an exactly-once external-write guarantee.
  Process death (or shutdown during a DB outage) after external writes but before
  settlement retains the existing cross-system gap: restart performs a fresh sync,
  without reconstructing or backfilling an uncommitted old change receipt.
- `CashFlowEffectService` owns durable CASH discovery, preview/confirmation,
  compensation, and the NAV gate.
- `FutuSyncReceiptService` owns the best-effort Feishu receipt after a real Futu write; delivery failure is reported separately from sync success.
- `NavHistoryReceiptService` renders and sends the one-message multi-account NAV receipt; `NavReceiptOutboxService` persists it first and retries delivery independently from NAV success.
- `scripts/portfolio_scheduled_job.sh` owns production ordering: lx/sy Futu sync first, then the morning multi-account NAV job.
- `AccountNavRecorderService` owns snapshot build, NAV write, and holdings
  snapshot persistence; its embedded Futu path observes CASH and syncs MMF.
- `DailyReportPayloadService` consumes the already-built snapshot and NAV fact.
  It does not fetch prices or write NAV.
- `ReportQueryService` owns read-only full-report queries. Synthetic NAV preview
  exists only here through `NavPreviewService`.
- `scripts/publish_daily_report.py` is the only daily HTML publisher.

The old public daily-report domain is invalid. Publishing creates local static
artifacts only and returns `public_url=null` with
`public_url_status=disabled`.

## Storage Boundaries

Storage access goes through `PortfolioStorageProtocol` and `create_storage()`
(`src/storage/{protocol,factory}.py`), supporting two backends controlled by
`storage.backend`:

- **`sqlite` (`src/storage/sqlite/*`)**: local WAL SQLite primary database
  (`portfolio.sqlite3`, mode `0600`) with single-transaction atomic NAV +
  `holdings_snapshot` persistence, `effect_apply_receipts` (with unique Futu
  posting guard), `accounts`, `account_groups` / `account_group_members`, and
  `holding_audit_log`. Ordinary startup never silently creates a missing DB;
  cold start uses `pm storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm`.
- **`feishu` (`src/feishu_storage.py`, `src/feishu/repositories/*`)**: legacy
  default and migration read source. Core tables remain `holdings`, `cash_flow`,
  `nav_history`, and `holdings_snapshot`; optional tables are `transactions`
  (legacy read-only archive), `compensation_tasks`, and `schema_version`.
  Feishu Bitable-only entrypoints (`events`, `holdings changes`, `migrate_schema`)
  reject `storage.backend: sqlite` with `FEISHU_BACKEND_REQUIRED`.

All SQLite, workflow-DB, evidence, and direct-CLI writers acquire
`${PM_DATA_DIR}/locks/host-quiesce.lock` (`LOCK_SH`), while consistent recovery
backups (`pm storage backup --mode consistent-recovery`) acquire `LOCK_EX`
across the three SQLite databases (`portfolio.sqlite3`,
`cash_flow_effects.sqlite3`, `pm_operation_state.sqlite3`), local evidence
directories (`futu_sync_receipts/`, `nav_valuation_evidence/`,
`compensation_tasks.jsonl`), and external `FUTU_MMF_FUNDING_DIR` digests.

## HTTP Listener & Auth Isolation

`scripts/serve.py` runs a single Uvicorn process with `proxy_headers=False` and
`forwarded_allow_ips=[]`:

- Primary loopback socket (`127.0.0.1:8765`): serves same-host OM `/api/v1/*`,
  `/health`, `/quality/status`, CLI routes, and loopback-only
  `/internal/backup-quiesce/*`.
- Optional private/Tailscale socket (`service.lynx_api.enabled: true`): serves
  only `/api/lynx/v1/*` with CIDR allowlisting, constant-time Bearer token auth
  (`pm-lynx-api-token` / optional read & rotation credentials), and route-level
  `read`/`write` scopes. Non-loopback requests to any non-Lynx route always
  return `403 LOOPBACK_ONLY_ROUTE`.

## Current Risks

- Cross-database coordination between `portfolio.sqlite3` and the two workflow
  SQLite databases (`cash_flow_effects.sqlite3`, `pm_operation_state.sqlite3`)
  is not a single multi-file transaction; deterministic recovery relies on
  `effect_apply_receipts`, `host-quiesce.lock`, and `pm cash-flow effects recover`.
- Under `storage.backend: feishu`, cross-table writes remain non-transactional
  and schema changes stay doc/check-driven.
- Some historical Python API tests still instantiate `PortfolioSkill`; keep that
  path covered but do not grow it.
- Multi-account `account_groups` compute lossless 80-digit `Decimal` holdings
  aggregation (`src/domain/group_aggregation.py`) and explicitly expose
  `valuation_completeness` and `composite_nav_supported: false`; missing prices
  or FX remain `null` rather than zero-filled.

## Next Architecture Priorities

1. Keep shrinking compatibility behavior in `skill_api.py`.
2. Execute the controlled production cutover from Feishu to SQLite under the
   Phase 0–4 migration runbook (`docs/migrations.md`).
3. Maintain zero OpenAPI drift for both OM (`contracts/om-api/v1.openapi.json`)
   and Lynx (`contracts/lynx-api/v1.openapi.json`).
