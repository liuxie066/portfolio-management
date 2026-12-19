# Changelog

## 0.2.40 - 2026-12-19

- Return cash flows from `GET /api/v1/cash-flows` in ascending Beijing business date order, then by record ID for the same day, so Feishu and SQLite return the same sequence.

## 0.2.39 - 2026-12-19

- Keep the existing Futu cost when a native floating-point observation differs by exactly one step and all identity, precision, quantity, multiplier and activity checks pass. Record the decision locally and keep write verification exact.
- Verify the entire SQLite holdings batch before commit and roll it back on mismatches. Report possible partial writes separately and check unchanged and cleared positions on final readback.
- Include exact costs in v3 holdings receipts for new NAV captures. Preserve historical recovery and prevent older quality results from certifying current costs.

## 0.2.38 - 2026-12-18

- Explain missing daily and annual P&L in business shadow comparisons when both successful trials prove the same history gap, market closure or absent prior-year baseline. Keep the missing values visible without substituting zero.
- Reject incomplete histories, conflicting evidence and fabricated values. Keep monthly P&L and other metrics strict, and exclude shadow results with exceptions from full cutover eligibility.

## 0.2.37 - 2026-12-18

- Limit scheduled daily NAV and resume jobs to LX and SY. Daily jobs and business parity use `nav.accounts` (default `lx,sy`) while HB history remains available for queries, backup and recovery.
- Scope shadow cash flows, FX and API comparisons to the selected accounts. Reject unresolved cross-boundary transfers, invalid NAV metrics and missing snapshot digests. Preserve full-storage integrity and cutover checks.

## 0.2.36 - 2026-12-18

- Reduce repeated OpenD option history requests during dual-backend parity checks by sharing closing prices across HTTP and NAV calculations within each run. Preserve the first request failure even when overlapping contracts later succeed.

## 0.2.35 - 2026-12-18

- Preserve exact `avg_cost` precision end-to-end across holdings, snapshots, Futu balance sync, and reconciliation with fail-closed client wire round-trip and fresh-readback checks.
- Add shared option market close evaluation, allowlist-sanitized NAV parity precheck/diagnostics, and explicit foreign-currency FX confirmation coverage reporting.
- Stabilize non-Futu valuation evidence ordering and single-batch parity prefetch, and add backward-compatible SQLite schema v2 lossless source timestamp storage.

## 0.2.34 - 2026-12-17

- Keep Feishu as the default and add optional SQLite storage with migration audits, shadow comparisons, consistent backups and empty-directory recovery.
- Add account groups, manual holdings snapshots, cash-flow and sync-gap queries, and authenticated Lynx API access.
- Return the documented distribution object from the full report API.

## 0.2.33 - 2026-12-04

- Retry transient Feishu tenant-token network failures with short, bounded backoff so cash-flow scans can recover while preserving deadline budgets and token caching.

## 0.2.32 - 2026-11-26

- Retry temporarily unready Feishu reads with bounded, deadline-aware backoff so MMF verification can recover without replaying successful writes.

## 0.2.31 - 2026-11-26

- Wait briefly for both restarted workers to reach their verified Python entry points and target directories before accepting health, including during rollback. Persistent identity mismatches still fail and retain automatic-trigger protection.

## 0.2.30 - 2026-11-26

- Expose complete, read-only submitted Cash Flow facts for OM withdrawal reservations, with account isolation and trusted freshness evidence.
- Preserve partial-result errors for malformed account ownership and nested invalid values instead of returning a trusted empty response or serialization failure.

## 0.2.29 - 2026-11-26

- Accept the installed listener launcher during controlled upgrades by verifying the running Python and script entry points before and after activation, without rewriting service units.

## 0.2.28 - 2026-11-26

- Activate verified, prepared Linux releases through a previewed and confirmed upgrade with service health checks and recovery receipts.
- Maintain historical versions after successful upgrades while preserving the current version, actual rollback version, runtime data and active dependencies.

## 0.2.27 - 2026-11-26

- Show stocks, funds, signed option exposure, and cash including pending assets in NAV receipts without changing valuation or available cash.
- Split account details into assets, returns, and allocation rows, and separate normal price summaries from warnings.

## 0.2.26 - 2026-11-25

- Recover temporarily throttled Feishu reads with bounded, deadline-aware retries and server wait hints, without replaying business writes.
- Add sanitized per-attempt request diagnostics to investigate rate-limit contention across PM processes.
- Avoid one duplicate account-wide read during Futu cash synchronization while preserving conflict checks and write verification.

## 0.2.25 - 2026-11-23

- Preserve Feishu HTTP status, business error details and request log IDs in failed synchronization diagnostics.
- Retain completed cash and money-market fund results in failed Futu sync receipts, mark unstarted stages accurately, and distinguish pending-asset validation failures.

## 0.2.24 - 2026-11-23

- Show Futu pending assets separately in holdings and count them once in total assets and NAV, without inflating stock or available cash.
- Reconcile pending assets against the same broker balance snapshot and block official NAV when the evidence is missing or inconsistent.

## 0.2.23 - 2026-11-21

- Reduce OpenD connections during batch holdings validation by reusing one account snapshot per event attempt.

## 0.2.22 - 2026-11-20

- Prepare a new PM release offline from a shared wheel directory, keeping the running service untouched until the release has been checked.

## 0.2.21 - 2026-11-20

- Reconcile confirmed Futu money-fund transfers using shared account files. Show the in-transit value once in holdings and NAV, then use the settled balance after credit.

## 0.2.20 - 2026-11-20

- Preserve verified option contract multipliers in NAV holdings snapshots so unchanged Futu captures pass validation and option valuation retains the correct multiplier.

## 0.2.19 - 2026-11-19

- Sync long and short Futu option positions with their contract multipliers and value them at Futu closing prices in daily NAV and portfolio analysis.
- Reconcile account cash and money-market funds as separate Holdings records and keep external cash-flow confirmation separate from broker cash writeback.
- Require verified morning Futu holdings evidence for official NAV and support replay from archived valuation evidence.

## 0.2.18 - 2026-11-19

- Accept Feishu millisecond timestamps in holdings metadata so Cash Flow scans and Futu holdings synchronization can read valid records.

## 0.2.17 - 2026-11-18

- Preserve completed cash-flow effects when verified audit timestamps change without changing financial facts.
- Keep single and batch NAV caches consistent with confirmed writes, and rebuild the NAV index once per update.
- Hold ambiguous receipt sends for inspection and preserve force-refresh through batch quote fallback.
- Share daily report projections and event handling, and route historical NAV corrections through journaled maintenance.

## 0.2.16 - 2026-11-18

- Restore service-mode daily report publishing by keeping internal valuation write capabilities out of HTTP responses while preserving report facts and direct-service validation.

## 0.2.15 - 2026-11-18

- Clarify daily reports with account and recording status, valuation notes, accessible navigation, responsive holdings, and self-contained light/dark layouts.
- Preserve unknown amounts across reports and CLI output, and make pending cash-flow receipt limits explicit.
- Refresh canonical NAV evidence for capital facts, cash-flow gates and quality checks; reject explicitly incomplete snapshots and preserve cash-flow identity when source reads fail.
- Reduce period-return computation and allocation without changing financial results or historical ordering semantics.

## 0.2.14 - 2026-11-13

- Publish runtime-only archives and SHA-256 checksums, excluding tests, development records and release tooling while preserving required configuration, schemas and operational scripts.
- Install verified release packages by default; require explicit `--source` for full Git checkouts and preserve existing configuration and runtime data.
- Check package contents and offline installation behavior before publishing, and verify uploaded release assets against the built files.

## 0.2.13 - 2026-11-06

- Add opt-in monitoring and durable receipts for non-Futu stock and non-MMF fund changes in the Feishu holdings table, with a silent initial baseline and explicit account scope.
- Confirm deletions through complete observations, preserve trusted baselines across invalid data, and reconcile duplicate holdings through the existing repair workflow.
- Add local holdings change initialization, preview, scan and status commands; keep background monitoring disabled by default.
- Preserve exact decimal values in holdings comparisons and keep local status checks free of directory-creation side effects.

## 0.2.12 - 2026-10-30

- Send compact PM receipts for verified background Futu stock and ETF quantity changes, while keeping unchanged, cost-only and MMF-only refreshes silent.
- Persist quantity-change receipts with refresh completion and retain the original change during settlement retries.
- Propagate valuation deadlines through Feishu token, holdings, pagination and retry reads, with explicit dependency-timeout results.

## 0.2.11 - 2026-10-29

- Label holdings synchronization receipts as Futu-specific so they are not mistaken for changes across all brokers.
- Keep public NAV freshness regression tests independent of the current date.

## 0.2.10 - 2026-10-28

- Require the quality contract to pass on the exact release commit before publishing a GitHub Release, and verify tag identity and publication results.
- Clarify delivery authorization boundaries, timing evidence, and early adapter boundary validation while preserving independent QA.

## 0.2.9 - 2026-10-27

- Persist Futu holdings refresh admission by `(account, request_id)` before returning HTTP 202, deduplicating retries even after completion.
- Process fresh-state full syncs serially without user receipts, recovering pending work after restarts and temporary live storage or ownership-path failures.
- Keep acceptance separate from sync completion; interrupted settlement can cause external effects to repeat.

## 0.2.8 - 2026-10-26

- Add a default-disabled Agent interface for previewing and explicitly confirming missing Hong Kong holding names with exact record grants, expiring previews, and durable result readback.
- Keep Agent name completion scoped to one record without account-wide refreshes or notification enqueue, preserving existing names and other field blockers.

## 0.2.7 - 2026-10-26

- Complete empty non-Futu Hong Kong stock names from matching public market evidence while preserving existing names and write safeguards.
- Reject unknown holding currency codes and offer evidence-labelled HDK-to-HKD corrections through explicit confirmation, preserving NAV blocking until resolved.

## 0.2.6 - 2026-10-14

- Keep Cash Flow scans independent of incomplete non-cash Holdings while preserving strict cash and NAV validation.
- Dispatch failed scan receipts immediately, retry them through the receipt timer, and show their original occurrence time and current recovery status.
- Serialize Cash Flow receipt delivery for the same database on one host, including callers with different data directories.

## 0.2.5 - 2026-10-14

- Distinguish Cash Flow and Holdings cash-change receipts and avoid pending-action warnings for already processed observations.
- Complete empty domestic fund names from exact-code evidence on Holdings events, preserving user-entered names and preventing repeated uncertain writes.
- Include manual table-edit instructions in Holdings repair receipts.

## 0.2.4 - 2026-10-09

- Restore non-Futu Holdings valuation through the storage conversion facade.
- Keep scoped valuation reads free of price, FX, and holdings cache writes.

## 0.2.3 - 2026-10-01

- Add a non-Futu Holdings valuation scope for options-monitor assignment scenarios,
  with a complete broker inventory and source provenance; keep the existing
  all-holdings scope as the default.
- Validate included asset quotes and FX provenance, marking incomplete evidence
  partial instead of accepting stale fallback valuations.

## 0.2.2 - 2026-09-29

- Restore routine daily NAV recording when target-period evidence is unavailable,
  while retaining valuation observation time and existing safety checks.

## 0.2.1 - 2026-09-28

- Add macOS LaunchAgent installation, preflight, and Keychain delivery for
  Feishu credentials.
- Add PM CLI status discovery and preview-first config initialization, including
  a Futu SDK import check in the active Python interpreter.

## 0.2.0 - 2026-09-28

- Block final daily NAV writes unless holdings, prices, and FX are proven for
  the target trading date; keep the last confirmed NAV when evidence is missing.
- Refresh public NAV history from canonical Feishu data so API reads see
  successful writes made by the separate scheduled process.

## 0.1.49 - 2026-09-26

- Use Futu CN, HK, and US trading calendars to update daily NAV when any
  market trades, and require fresh calendar evidence before Cash Flow writes.

## 0.1.48 - 2026-09-14

- Read fresh cash holdings after external syncs across service and skill queries.
- Add guarded historical cash restatement with daily FX provenance, canonical NAV
  recalculation, immutable backups, resumable writes, and rollback.

## 0.1.47 - 2026-09-13

- Request and validate refreshed CNH account summaries for Futu fund valuations,
  preserving native-currency cash balances and rejecting unsafe currency fallbacks.

## 0.1.46 - 2026-08-29

- Restore a clean Ruff baseline for the compatibility API and daily-report
  entrypoints while preserving their existing import and bootstrap behavior.

## 0.1.45 - 2026-08-29

- Centralize Feishu Bitable event normalization shared by Holdings and Cash
  Flow listeners, preserving their existing service contracts while removing
  duplicated parsing logic.

## 0.1.44 - 2026-08-29

- Add a loopback-only asynchronous Futu holdings refresh endpoint for
  options-monitor, with account-scoped full-sync serialization and silent
  background execution.
- Publish the immutable `pm-api-v1.0.0` contract and keep its validation schema
  stable across supported Python runtimes.

## 0.1.43 - 2026-08-25

- Display the compound annual growth rate in each successful NAV History
  receipt account row beside MTD and YTD performance, preserving the existing
  NAV calculation and showing unavailable values explicitly.

## 0.1.42 - 2026-08-19

- Confirm non-Futu cash-flow effects automatically: the system now detects
  whether a deposit/withdraw is already reflected in the broker cash holding
  (apply_delta vs already_reflected) instead of requiring the operator to pick
  manually, avoiding double-counting when holdings were edited by hand; a clear
  error shows current/baseline/event amounts when the decision is ambiguous.
- Make historical NAV valuation evidence digests deterministic so the
  prepare-and-write CAS flow works across separate invocations.
- Allow overwriting an existing NAV row whose pnl/ytd_pnl are legitimately empty
  (weekend gap or missing year-end baseline) instead of failing on the write
  guard.

## 0.1.41 - 2026-08-18

- Close operation-state SQLite connections after every transaction to prevent
  descriptor exhaustion in the resident Bitable event workers.
- Add allowlisted callback-stage logs for event delivery and routing failures
  without exposing raw payloads, exception messages, or business values.

## 0.1.40 - 2026-08-16

- Add month-to-date NAV change to the consolidated multi-account NAV receipt.
- Split the operation-state SQLite store into focused base/schema/mixin modules
  without changing the persisted schema or runtime behavior, and fix the default
  data-directory resolution that moved with the refactor.
- Route diagnostic and warning output through the logging module instead of
  stdout so the HTTP service stdout stays clean.
- Deduplicate canonical-JSON helpers, remove dead imports and package re-exports,
  and stop tracking AI review artifacts under docs/reviews.

## 0.1.39 - 2026-08-14

- Recover a legacy NAV Holdings snapshot from its exact durable receipt when
  current Holdings changed after the failed run.
- Recompute record, raw, and normalized digests and rerun current Holdings
  validation before creating historical valuation evidence.
- Permit only receipt-bound historical evidence to replay against healthy but
  newer Holdings while preserving fresh cash-flow gates and both audit digests.

## 0.1.38 - 2026-08-14

- Preserve immutable normalized valuation evidence when a confirmed Daily NAV
  write is blocked by supported cash-flow gates.
- Add exact account/date valuation replay through fresh Holdings and cash-flow
  authority checks without refetching prices.
- Add preview-first historical evidence preparation from dated OpenD and
  Eastmoney facts with explicit FX and digest-confirmed persistence.

## 0.1.37 - 2026-08-14

- Treat direct non-Futu cash holding edits as authoritative manual baselines,
  while preserving Futu OpenD and compensation ownership.
- Require an explicit `apply_delta` or `already_reflected` choice before
  applying non-Futu deposit or withdrawal effects to Holdings.
- Render Cash Flow NAV refusals as actionable user-facing receipts while
  retaining structured diagnostics for operators.

## 0.1.36 - 2026-08-06

- Corrected the Feishu two-application authority model so the Agent identity
  owns conversations, receipts, and every Base read/write/synchronization path,
  while the Listener identity is confined to Holdings and Cash Flow event
  subscription and long-connection ingress.
- Added canonical `feishu.agent` and `feishu.listener` configuration with
  fail-closed legacy-role detection, no cross-role fallback, redacted plaintext
  shadow diagnostics, and isolated explicit user-token behavior.
- Added role-named systemd encrypted credentials, least-privilege unit grants,
  canonical mapping and credential capability gates, and an activation preflight
  that blocks service enablement when either role is not ready.

## 0.1.35 - 2026-08-05

- Separated Feishu Bitable and Conversation application roles across Base API,
  event-listener, and receipt paths, with fail-closed named systemd encrypted
  credentials, least-privilege unit grants, and redacted configuration checks.
- Established canonical Feishu Bitable contracts for holdings, cash flow, NAV,
  snapshots, transactions, and compensation data, preserving raw field state
  through strict validation, serialization, fresh readback, and cache updates.
- Hardened holdings mutation identity, cash-flow completion and FX authority,
  complete NAV reads/finality, replayable valuation snapshots, exact-set
  snapshot recovery, and local-authoritative compensation lifecycle handling.
- Hardened cash-flow and Futu receipt action contracts so only executable,
  validated operator actions are rendered as actions while informational
  guidance remains non-executable.
- Deployment requires provisioning both named encrypted Feishu credentials,
  publishing the Bitable app permissions/event configuration, subscribing the
  intended Base, and passing the secure local preflight before explicitly
  enabling the Holdings event listener.

## 0.1.34 - 2026-08-01

- Corrected combined and holdings-compatible Feishu Bitable subscription
  requests by omitting the unsupported `event_type` query parameter while
  preserving exact Base targeting and callback event registration.
- Aggregated scheduled Holdings lifecycle changes into the single durable Daily
  NAV receipt, retaining every Case/Event audit fact while suppressing noisy
  per-Case task receipts and bounding actionable detail.
- Added field-specific `holdings-precondition.v2` tokens with atomic legacy-case
  migration, stable semantic case keys, preserved valid `keep-current`
  confirmations, and consistent notify/listener/apply/NAV compatibility checks.
- Aligned Futu cash with the aggregate observation-only contract: CNY/USD/HKD
  cash remains source evidence, no per-currency CASH holding or reconciliation
  effect is generated, and NAV quality uses the new aggregate dataset identity.
- Accepted strict JSON-text string arrays for the documented Holdings `tag`
  text/JSON field, including `"[]"`, while malformed, non-list, and mixed-type
  values remain nonblocking invalid evidence.
- Deployment note: before the first production v2 materialization, suspend
  Holdings materializers and operation-receipt dispatch, take a paired operation
  database backup, and verify exact canary case/event/outbox deltas plus SQLite
  integrity. After a v2 token is persisted, the preceding binary cannot consume
  it; rollback must restore the paired database backup, and normal operation is
  forward-fix only.

## 0.1.33 - 2026-08-01

- Restored holdings `created_at` and `updated_at` writes and cache snapshots to
  canonical `YYYY/MM/DD`, while accepting the immediately preceding full
  timestamp representation on reads so mixed production rows no longer block
  holdings preload and synchronization.
- Unified repository materialization and standalone holdings validation on one
  strict shared date parser, retaining aggregate fail-closed cache publication
  for malformed source rows.
- Preserved manually maintained `asset_class` values for funds and cross-market
  securities unless exact instrument evidence proves their economic exposure,
  with versioned policy identity carried into validation cases and NAV
  preflight snapshots.

## 0.1.32 - 2026-08-01

- Added asset-type-driven holdings validation and completion for `currency` and `current`, with durable conflict receipts and exact-record human confirmation before ambiguous corrections.
- Added durable Feishu Bitable event ingress, holdings reconciliation state, and fail-closed NAV preflight so newly added or edited holdings are validated before valuation.
- Added one combined long-connection listener for configured holdings and cash-flow tables, with strict target routing, event collision detection, exact-record fresh reads, retryable inboxes, and receipt outboxes.
- Added automatic completion of repository-owned cash-flow generated fields for valid CNY rows, while requiring exact-record confirmed FX evidence for foreign-currency rows and keeping CASH holding effects separate.
- Added the official Feishu event SDK and installer-owned listener unit, which remains disabled until the separate Base subscription and activation preflight succeeds.

## 0.1.31 - 2026-07-28

- Removed `exchange_rate_date`, `exchange_rate_source`, and `exchange_rate_evidence_type` from the production Feishu `cash_flow` contract, projections, migrations, and models; retained FX evidence only in local operation state.
- Added fail-closed FX confirmation/readback handling, idempotent legacy evidence migration, and explicit refusal of provider FX applies that lack the application confirmation workflow.
- Made real NAV success and failure receipts durable through a SQLite outbox with atomic dispatcher claims, bounded retry leases, and a five-minute systemd retry timer.
- Preserved per-account failure stages in consolidated NAV receipts and prevented immediate duplicate sends when remote delivery succeeded but local terminal-state persistence became unknown.
- Hardened Linux installation ownership for operation-state data and reports, with schema v1-to-v2 migration and regression coverage for concurrency, restart, permissions, and failure delivery.

## 0.1.30 - 2026-07-27

- Restored Futu MMF synchronization by serializing holdings `created_at` and `updated_at` values as `YYYY-MM-DD HH:MM:SS` text, matching the production Feishu holdings schema across single and bulk write paths.

## 0.1.29 - 2026-07-27

- Accepted the documented Futu account-funds response shape, which omits `acc_id` from the returned DataFrame, while retaining explicit account selection and the independent account-list authority check.

## 0.1.28 - 2026-07-27

- Queried Futu account information with the market-supported HKD or USD conversion currency instead of the rejected `Currency.NONE`, while preserving authoritative per-currency cash evidence and failing closed for unsupported markets.

## 0.1.27 - 2026-07-26

- Added a versioned PM runtime and data-quality producer with atomic artifacts, independently authenticated `GET /quality/status`, account-scoped OpenD mapping/sync/replica checks, and a local fail-closed official NAV gate.
- Kept securities-account cash and fund-account MMF as separate quality datasets, with `pm.cash_like_assets` trusted only when both components have complete successful evidence under the accepted CNH/CNY rules.
- Added an opt-in independent 15-minute `portfolio-quality-refresh.timer` without coupling the check to holdings, cash/MMF, or NAV writes.
- Made Futu sync receipts record complete account mapping, source/snapshot/readback/finality evidence and fail closed on partial writes or ambiguous account selection.
- Made PM runtime checks enforce the accepted morning/evening schedule with a 15-minute grace, reject stale receipts at both the producer and local NAV gate, and publish redacted failed-attempt evidence when OpenD query/validation fails before a business write.
- Bound trusted OpenD snapshots to verified REAL accounts, forced refresh, complete position pagination, one full positions/cash/MMF generation, and a redacted payload digest.
- Added a local read-only OpenD account-discovery command for explicit `lx`/`sy` mapping; it returns only the required authority fields and fails closed on empty, incomplete, or duplicate account lists.
- Fixed all Feishu holdings write paths to serialize datetime fields as millisecond timestamps, resolving the production cash/MMF `DatetimeFieldConvFail` while preserving unknown average cost as missing.

## 0.1.26 - 2026-07-24

- Added a tag-triggered GitHub Actions workflow that publishes releases for pushed `v*` tags with repository-scoped `GITHUB_TOKEN` credentials.
- Kept release publication idempotent by accepting existing published releases, publishing existing drafts, and verifying remote tags before creating new releases.
- Removed the release path's dependency on local GitHub CLI keyring access while retaining generated notes, bounded runtime, and minimal `contents: write` permissions.

## 0.1.25 - 2026-07-24

- Bounded multi-account valuation-evidence requests with one shared absolute deadline and one merged quote/FX snapshot across all requested accounts.
- Returned explicit partial account and quote evidence when the request budget is exhausted, without continuing later account or provider work in the background.
- Made Sina batch the primary US quote path, limited Finnhub supplements to one short request budget with circuit breaking, and removed provider URLs and tokens from pricing errors and logs.

## 0.1.24 - 2026-07-24

- Added a read-only loopback valuation-evidence endpoint for multi-account consumers, returning current non-option holdings, supplemental quotes, explicit CNY FX evidence, quote provenance, freshness, and per-account quality.
- Reused the canonical valuation and shared run quote pool so options-monitor can request assignment underlyings without introducing a second pricing path.
- Kept CNY cash and MMF on fixed identity pricing, stale or missing evidence explicit, and all portfolio, NAV, and holdings state unmodified.

## 0.1.23 - 2026-07-23

- Sent Futu holdings-sync and NAV History receipts as Feishu post messages with native titles instead of unparsed Markdown headers.
- Converted receipt section headings into bold post content while keeping heading markers out of the visible message body.
- Preserved existing receipt content, dry-run behavior, notification failure isolation, and the legacy text-message API.

## 0.1.22 - 2026-07-23

- Shared successful market quotes across accounts within one daily NAV run, keyed by canonical code and market type.
- Kept failed quotes retryable with bounded attempts while preserving stale-price policy, provider diagnostics, and account isolation.
- Added run-level quote reuse and retry metrics to job results and consolidated NAV receipts.

## 0.1.21 - 2026-07-23

- Removed twelve unused internal report, cash, NAV-performance, configuration, and local-cache methods.
- Kept the cleanup deletion-first by using the existing direct calculation and batch cache paths instead of retaining redundant wrappers.
- Preserved compatibility and test-only APIs, with the full 711-test suite still passing.

## 0.1.20 - 2026-07-22

- Aligned the NAV History and Futu sync Feishu receipts with the options-monitor flat-markdown shell: `# PM · 回执 · ...` header, `标签｜值` fields, emoji status, and `##` sections with empty sections omitted.
- Flattened per-account NAV receipt details into single rows and dropped the redundant `告警：无` footer when no warnings exist.
- Added a shared `render_receipt` shell module with regression coverage for field flattening, empty-section omission, and placeholder values.

## 0.1.19 - 2026-07-21

- Added versioned NAV finality provenance so the canonical daily job skips only trustworthy final rows and fails closed on legacy or mismatched records.
- Made NAV overwrite behavior opt-in across public CLI, service, publisher, initialization, close, and maintenance write paths.
- Preserved finality through local NAV index refresh and restart reconstruction, using fresh remote duplicate-audit facts for existing-row decisions.
- Refused Feishu `FieldNameNotFound` compatibility retries that would drop authoritative `details.finality` from single or batch NAV writes.

## 0.1.18 - 2026-07-19

- Hardened financial writes with decimal-safe validation, idempotency, oversell prevention, durable compensation, and truthful partial-write reporting.
- Corrected Futu synchronization to preserve broker-reported quantities and true `average_cost`, with safer installer credential handling and empty-snapshot guards.
- Added recoverable NAV History write/repair state machines and tightened pricing, FX, deadline, cache-only, and market-time correctness.
- Strengthened Feishu storage consistency and loopback service safety, including timeout-aware batching, schema validation, and explicit outcome-unknown handling.

## 0.1.17 - 2026-07-17

- Added read-only MTD/YTD capital facts for per-account total-asset bridge analysis, including explicit period anchors, portfolio change, and cash-flow evidence.
- Exposed the capability through the loopback HTTP API and service client while preserving unavailable and partial upstream evidence instead of coercing missing values to zero.
- Added application, client, HTTP, documentation, and regression coverage for the new analysis boundary.

## 0.1.16 - 2026-07-17

- Added signed year-to-date NAV change to each successfully written account in the consolidated NAV History receipt.
- Displayed unavailable YTD NAV change explicitly as `-` and added regression coverage for positive, negative, and missing values.

## 0.1.15 - 2026-07-17

- Added the previously omitted fund allocation to NAV History receipts so the displayed stock, fund, and cash ratios account for the full portfolio.
- Replaced verbose per-account pricing diagnostics with one compact aggregate price status while keeping genuine warnings readable as separate lines.
- Added regression coverage for healthy aggregate pricing summaries and account-specific stale or missing price alerts.

## 0.1.14 - 2026-07-16

- Removed eight unused private compatibility and helper methods from the Skill, storage, portfolio, and pricing facades.
- Removed the obsolete imports left behind by those methods without changing public CLI, service, or Python compatibility behavior.
- Kept the cleanup deletion-only: 66 lines removed with the full test suite still passing.

## 0.1.13 - 2026-07-16

- Added an explicitly enabled, loopback-only portfolio HTTP API systemd service for same-host consumers such as options-monitor.
- Kept the API service independent from NAV/Futu timers and fixed its supported long-running bind to `127.0.0.1:8765`.
- Updated the Linux installer and deployment/service documentation with the opt-in `--enable-api-service` workflow and unauthenticated loopback safety boundary.

## 0.1.12 - 2026-07-16

- Classified currency-valued virtual-asset account buckets as `crypto`, added
  fixed FX-backed pricing for `*-CRYPTO-{CNY,USD,HKD}` identifiers, and kept
  them out of cash/MMF aggregation. The production Binance records use
  `TRADING-CRYPTO-USD` and `WALLET-CRYPTO-USD`, with the broker retained in the
  dedicated `broker` field.
- Removed obsolete MCP, storage-factory, migration-state, module-export, and
  compatibility HTTP surfaces, together with historical audit/pattern/failure
  artifacts, and aligned the documentation with the current CLI + local HTTP
  service architecture.
- Dropped the unused `mcp` and `pytz` dependencies, using the standard-library
  timezone implementation and direct current service/storage paths instead.

## 0.1.11 - 2026-07-16

- Made `--group-cash` automatically use asset-level distribution so rows with
  the same asset code are merged across accounts and brokers.
- Renamed the combined cash/MMF distribution row to `现金及等价物` while
  retaining the stable `CASH+MMF` code and per-account breakdown.
- Added CLI, application-service, reporting, and documentation coverage for
  the consolidated lx/sy holdings distribution workflow.

## 0.1.10 - 2026-07-16

- Added `pm futu sync` to synchronize Futu cash, MMF, STOCK/ETF quantities,
  and `avg_cost`, using only Futu `average_cost` with empty-snapshot and
  unsupported-position safety guards.
- Added best-effort Feishu receipts for real Futu synchronization and one
  consolidated multi-account NAV History run, reusing only the three
  `OM_FEISHU_BOT_*` credentials from options-monitor.
- Split production scheduling into a Monday-Saturday 08:10 Beijing morning
  workflow (lx/sy sync, then one lx/hb/sy NAV job) and a Monday-Friday 17:10
  Beijing holdings-only workflow, with a shared lock and persistent timers.
- Updated the Linux installer, service/CLI interfaces, documentation, and
  regression coverage for the new synchronization and scheduling boundaries.

## 0.1.9 - 2026-06-30

- Added asset-level position distribution for CLI and service callers,
  including multi-account merging by asset code.
- Preserved per-account and broker breakdowns, with optional cash/MMF grouping
  and quantity-only output.
- Made the initial NAV audit test independent of the rolling default audit
  window.

## 0.1.8 - 2026-06-30

- Let confirmed daily NAV writes automatically reconcile system-managed fields
  for manually entered `cash_flow` rows before NAV calculation.
- Kept dry-run daily jobs as a non-mutating guard that reports pending
  `cash_flow` generated fields without writing Feishu.
- Added regression coverage for the write-mode reconcile path.

## 0.1.7 - 2026-06-02

- Made the Linux installer default systemd timer run daily at
  `08:10 Asia/Shanghai`, matching the next-day NAV recording workflow.
- Documented that weekend/holiday skipping applies to NAV dates, not timer run
  dates; Saturday runs are needed to record Friday NAV on the next day.
- Added calendar coverage for Saturday/Sunday timer runs resolving to the prior
  Friday business date.

## 0.1.6 - 2026-05-29

- Suppressed swapped MTD/YTD NAV-change audit false positives when both values
  legitimately share the same current-period fallback base.

## 0.1.5 - 2026-05-29

- Fixed MTD/YTD NAV change recording for new accounts that do not yet have a
  previous month-end or previous year-end NAV anchor.
- Kept MTD/YTD PnL on strict previous-period anchors while allowing NAV change
  to fall back to the first earlier NAV in the current month/year.
- Updated NAV audit and repair logic to distinguish strict period anchors from
  NAV-return fallback anchors.
- Added tests covering current-period fallback bases for NAV recording, audit,
  reconciliation, and NAV history indexing.

## 0.1.4 - 2026-05-25

- Fixed daily report payload assembly so scheduled Monday jobs can record the
  previous Friday's NAV without failing on a short natural-day NAV read window.
- Built recent NAV snapshots from the current NAV record plus loaded history,
  keeping dry-run and write-mode daily jobs on the same path.
- Documented the Linux production deployment split: `lx` runs with Futu
  cash/MMF sync, while `hb` and `sy` run normal daily NAV recording.
- Added deployment runbook notes for dry-run parity, explicit Asia/Shanghai
  timer scheduling, and Futu sync account scoping.

## 0.1.3 - 2026-05-25

- Added `scripts/install.sh` as a Hermes-style Linux bootstrap installer for
  clone/update, virtualenv creation, dependency installation, and deployment
  asset setup.
- Added a generated `pm` launcher for installed systems, defaulting to
  `/usr/local/bin/pm` for root Linux installs and `~/.local/bin/pm` for user
  installs.
- Updated systemd daily NAV jobs to invoke the same `pm` launcher used by
  operators, keeping manual and scheduled startup paths aligned.
- Hardened launch/install environment handling by clearing inherited Python
  environment variables that could shadow the installed checkout.
- Updated Linux deployment docs and runbooks around the new bootstrap install
  path while keeping timer activation explicit.
- Expanded installer coverage for launcher rendering, systemd unit behavior,
  and shell installer help output.

## 0.1.2 - 2026-05-25

- Added the unified `daily-job` workflow for single-account and multi-account
  NAV recording, including previous-business-day date resolution.
- Added duplicate `nav_history` auditing and write blocking to prevent repeated
  account/date rows.
- Added account NAV recording, daily NAV job, report payload, NAV preview, and
  NAV initialization application services.
- Moved Feishu table read/write behavior behind table-level repositories and
  kept mixins as thin storage facades.
- Removed the obsolete full-report alias layer and kept `skill_api.py` /
  `PortfolioSkill` as compatibility adapters only.
- Added YAML-based Linux installation and systemd timer support for scheduled
  daily NAV runs.
- Rewrote README, runbooks, service, architecture, dependency graph, schema,
  deployment, and Skill docs around the CLI + local service product boundary.
- Kept stale daily-report public URL publishing disabled; reports now document
  local artifacts with `public_url=null` and `public_url_status=disabled`.
- Expanded test coverage for config, CLI fallback behavior, service HTTP/client
  endpoints, daily NAV services, Feishu NAV repositories, Linux install, and
  report query boundaries.

## 0.1.1 - 2026-05-24

- Upgraded the portfolio CLI/service workflow around daily NAV calculation.
- Made `pm daily` derive NAV and position distribution from one priced snapshot.
- Added Feishu cash-flow reconciliation for manually entered ledger rows.
- Marked `transactions` as an optional capability table for the core NAV product.
- Consolidated Feishu schema documentation around manually maintained and system-filled fields.
- Simplified pricing around Yahoo Chart as the primary US price path with documented fallbacks.
- Removed retired compatibility scripts and moved NAV repair helpers under maintenance modules.
- Disabled stale public daily-report URL output; report publishing now returns local artifacts only.
- Added validation coverage for CLI/service daily bundles, NAV payloads, pricing, schema checks, and Feishu storage behavior.
