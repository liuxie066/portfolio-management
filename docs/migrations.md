# Schema Checks

`docs/schema.md` is the schema authority. Most Feishu table and field changes
remain manual. The Cash Flow effects migration has one narrowly scoped,
explicitly confirmed helper for its four new fields.

Inspect documented expectations:

```bash
python scripts/migrate_schema.py
python scripts/migrate_schema.py expectations
```

Compare the documented schema with live Feishu fields:

```bash
python scripts/migrate_schema.py check-live
python scripts/migrate_schema.py check-live --strict
```

`check-live` reads every page returned by the Feishu fields API. Strict mode
requires every documented core required field to have a compatible type;
optional type drift and extra fields are reported without blocking.

The type mapping follows the official Feishu Bitable fields API schema used by
the list-fields response: `1=text`, `2=number`, `3=single select`,
`4=multi select`, and `5=date`. A documented `datetime` alternative requires
type `5` with `ui_type=DateTime`; JSON payloads documented as `text/json` use
type `1`. Unknown type IDs fail required strict checks instead of being inferred.

Cash Flow effects fields can be previewed and then created:

```bash
python scripts/migrate_schema.py cash-flow-effects
python scripts/migrate_schema.py cash-flow-effects --apply --confirm
python scripts/migrate_schema.py check-live --strict
```

The helper creates only a missing `broker` field. It never creates
`exchange_rate_date`, `exchange_rate_source`, or
`exchange_rate_evidence_type`; the strict schema check reports those names as
forbidden if they appear in Feishu. Operator-view layout remains a manual
Feishu configuration step.

When `storage.backend: sqlite` is active, `scripts/migrate_schema.py` fails
closed with `FEISHU_BACKEND_REQUIRED`. SQLite schema versions are managed in
`portfolio.sqlite3`'s `schema_migrations` table via
`src/storage/sqlite/migrations.py`.

## Feishu to SQLite Migration & Cutover Runbook

The migration uses a single-writer cutover without permanent dual-write:
**Phase 0 Audit -> Phase 1 Lossless Import -> Phase 2 Isolated L1/L2 Parity ->
Phase 3 Short Maintenance Window Cutover (T0) -> Phase 4 Irreversible T1 &
Honest Recovery**. All subcommands are exposed both via `./pm storage <cmd>`
and the standalone script `python3 scripts/migrate_feishu_to_sqlite.py <cmd>`.

Interactive `./pm` invocations do **not** inherit systemd `EnvironmentFile=`
settings or systemd encrypted credentials (`CREDENTIALS_DIRECTORY`); before
running any phase below, explicitly export the target deployment's non-secret
config, data, reports, and isolated migration working directories (adjust if
your host uses non-default directories). Keep `PM_MIGRATION_DIR` **outside**
`${PM_DATA_DIR}`: `parity-check --shadow-effects-out` enforces path isolation
(`SHADOW_OUTPUT_PATH_CONFLICT` if inside `${PM_DATA_DIR}`) and requires a
brand-new output file on every run (`SHADOW_OUTPUT_ALREADY_EXISTS` if reused):

```bash
export PM_APP_DIR="/opt/portfolio-management/current"
export PM_RUN_USER="portfolio"
export PORTFOLIO_CONFIG_FILE="/etc/portfolio-management/config.yaml"
export PM_DATA_DIR="/var/lib/portfolio-management/.data"
export PM_REPORTS_DIR="/var/lib/portfolio-management/reports"
export PM_MIGRATION_DIR="/var/tmp/portfolio-migration"
sudo install -d -o "${PM_RUN_USER}" -m 0700 "${PM_MIGRATION_DIR}"
```

On Linux hosts configured with systemd encrypted credentials (see
`docs/deploy-linux.md`), do **not** write `app_secret` into `config.yaml`,
`EnvironmentFile`, or shell environment variables. Instead, define two
least-privilege helpers running as `${PM_RUN_USER}` with the same
`WorkingDirectory` and explicit deployment paths (so an operator logged in as a
different sudo-capable user can read `${PM_MIGRATION_DIR}` (`0700`) and
`${PM_DATA_DIR}` (`0750` / `0600` DBs) without loosening directory permissions):

- `linux_agent_pm`: transient `systemd-run` unit injecting **only**
  `pm-feishu-agent-app-secret` (never `pm-feishu-listener-app-secret`) for
  commands that read Feishu or require Agent identity (`audit-feishu`,
  `resolve-legacy-applying`, `import-feishu`, `parity-check`, and
  `cutover-baseline` / `config doctor` / `quality refresh` when
  `notifications.feishu.enabled` is `true`).
- `linux_service_pm`: transient `systemd-run` unit as `${PM_RUN_USER}` with
  **no** encrypted credentials, for local filesystem / SQLite commands
  (`verify-t0`, `diff-baseline`, `storage restore`, and `cutover-baseline` /
  `config doctor` / `quality refresh` when `notifications.feishu.enabled` is
  `false`).

```bash
linux_agent_pm() {
  local unit_name="portfolio-migration-once-$$-$(date +%s)"
  sudo systemd-run --wait --pipe --collect \
    --unit="${unit_name}" \
    --property=Type=oneshot \
    --property=User="${PM_RUN_USER}" \
    --property=WorkingDirectory="${PM_APP_DIR}" \
    --property=EnvironmentFile=/etc/portfolio-management/portfolio-management.env \
    --property=Environment=PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 \
    --property=LoadCredentialEncrypted=pm-feishu-agent-app-secret \
    /usr/bin/env \
    PORTFOLIO_CONFIG_FILE="${PORTFOLIO_CONFIG_FILE}" \
    PM_DATA_DIR="${PM_DATA_DIR}" \
    PM_REPORTS_DIR="${PM_REPORTS_DIR}" \
    PM_MIGRATION_DIR="${PM_MIGRATION_DIR}" \
    PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 \
    CREDENTIALS_DIRECTORY="/run/credentials/${unit_name}.service" \
    /usr/local/bin/pm "$@"
}

linux_service_pm() {
  local unit_name="portfolio-migration-local-$$-$(date +%s)"
  sudo systemd-run --wait --pipe --collect \
    --unit="${unit_name}" \
    --property=Type=oneshot \
    --property=User="${PM_RUN_USER}" \
    --property=WorkingDirectory="${PM_APP_DIR}" \
    --property=EnvironmentFile=/etc/portfolio-management/portfolio-management.env \
    /usr/bin/env \
    PORTFOLIO_CONFIG_FILE="${PORTFOLIO_CONFIG_FILE}" \
    PM_DATA_DIR="${PM_DATA_DIR}" \
    PM_REPORTS_DIR="${PM_REPORTS_DIR}" \
    PM_MIGRATION_DIR="${PM_MIGRATION_DIR}" \
    /usr/local/bin/pm "$@"
}
```

(On macOS with Keychain credentials, invoke `./pm` with
`PM_CREDENTIAL_BACKEND=keychain`, `PM_KEYCHAIN_FILE=...`, and
`PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1` per `docs/deploy-macos-operations.md`
instead of `linux_agent_pm`.)

### Phase 0: Pre-Migration Audit

```bash
linux_agent_pm storage audit-feishu \
  --export-dir "${PM_MIGRATION_DIR}/feishu-export-<ts>" \
  --json
```

Hard blockers (must be resolved on the Feishu backend before import):

- Missing, blank, or invalid `record_id` (`^[A-Za-z0-9_-]{1,128}$`).
- Any `account` value with leading/trailing whitespace or not matching lowercase
  slug `^[a-z0-9][a-z0-9_-]{0,63}$`.
- Duplicate keys in `holdings` `(account, broker, asset_id)`, `nav_history`
  `(account, date)`, or `holdings_snapshot` `(as_of, account, asset_id, broker)`
  / `dedup_key`, or NFKC/casefold/semantic broker collisions inside an account
  (e.g., `"Futu"` and `"富途"` coexisting).
- `cash_flow` duplicates detected by `CashFlowManualDatasetAudit` (covering
  `NULL` keys, stale non-null keys, and whitespace-padded brokers), or any
  non-null `dedup_key != ManualCashFlowFacts.expected_dedup_key` (refresh via
  `./pm cash-flow reconcile` first).
- Any unresolved `applying` or `compensation_pending` cash-flow effect, or any
  pending balance-mutating legacy `cash_holding_external_change` /
  `broker_cash_reconciliation` effect. Resolve legacy Feishu `applying` items
  on the Feishu backend first:

```bash
# 1. Dry-run reads live balances for every target and returns observed_snapshot_digest
linux_agent_pm cash-flow effects resolve-legacy-applying \
  --effect-id <EFFECT_ID> \
  --decision <mark_applied|mark_stale|mark_compensation_pending> \
  --reason "<audit reason>" \
  --dry-run --json

# 2. Confirmed resolution binds the exact per-target digest (mark_applied requires all
# targets at target balance; mark_stale requires all targets at before balance;
# partial/third balances permit only mark_compensation_pending, which still blocks
# Phase 0 until resolved to a clean terminal state)
linux_agent_pm cash-flow effects resolve-legacy-applying \
  --effect-id <EFFECT_ID> \
  --decision <mark_applied|mark_stale|mark_compensation_pending> \
  --observed-snapshot-digest <SHA256> \
  --reason "<audit reason>" \
  --confirm --json
```

Valid un-reconciled manual `cash_flow` rows (missing generated fields) are
preserved verbatim for lossless L1 parity and reported by ID for follow-up.

### Phase 1: Lossless Single-Transaction Import

```bash
linux_agent_pm storage import-feishu --target "${PM_MIGRATION_DIR}/portfolio-staging-initial.sqlite3" --dry-run --json
linux_agent_pm storage import-feishu --target "${PM_MIGRATION_DIR}/portfolio-staging-initial.sqlite3" --apply --confirm --json
```

- Writes into a new empty file only (`0600`), re-validating every non-null
  `cash_flow.dedup_key == expected_dedup_key`.
- Schema v2 preserves timestamp JSON types and millisecond values in nullable
  `*_raw_json` columns alongside human readable timestamp text; existing v1
  databases and recovery sets remain readable without automatic migration.
- Preserves original Feishu `record_id` values and original timestamps (including
  `NULL`) in `source_updated_at` / `legacy_updated_at`, stores import time in
  `imported_at_utc`, initializes `db_meta.write_seq = '0'`, and verifies
  `PRAGMA integrity_check == ok` and `PRAGMA foreign_key_check == []` on a fresh
  read-only reopen.

### Phase 2: Isolated L1 + Shadow Scan + L2 13-Route OM HTTP Parity

Business parity uses `nav.accounts` (default `lx,sy`) when `--accounts` is
omitted. Explicit selections must be a nonempty subset; HB is rejected under the
default scope before storage/provider access. Both CLI entry points and direct
shadow/L2 calls use this policy. Shadow scanners run per selected account,
compare whole relevant historical chains, and scope foreign/current/historical FX
checks to those accounts. A complete raw identity read first distinguishes a
true deletion from a move. Each parity scanner then receives only its current or
previously owned relevant identities, so its source count and source digest
exclude unrelated HB changes. Pending moves between selected accounts retain the
record identity and whole history. Pending moves into/out of the business scope
are refused as `SHADOW_ACCOUNT_BOUNDARY_CHANGE`, with the affected selected
accounts identified; resolve such migrations separately before acceptance. They
are never treated as deletions or used to compute HB scheduled state or HB NAV.
Already settled historical cross-account chains remain fully verified. Ordinary
(non-parity) scanner input and digest semantics are unchanged.
HTTP account discovery, valuation and both NAV scenarios use the selected scope,
including routes without an account argument. Unassigned holdings still retain
the existing global orphan protection. All 13 route groups / 25 cases, diagnostics
and nine NAV metrics plus snapshot digest remain checked. Each metric must
convert to a finite canonical number (zero remains valid); conversion failures
and non-finite values fail the gate even when both backends return the same bad
value. The snapshot digest must be a nonblank string; an invalid supplied digest
cannot be hidden by a valid lower-priority fallback.

Selected-account FX business counts are separate from the global historical
confirmation row-count invariant: both isolated copies independently retain the
common seed's full `COUNT(*)`, including historical accounts. A change in either
copy fails shadow parity without evaluating HB foreign-currency business facts.

#### Proved null metrics in business Scenario B

`nav_null_exceptions` records two independently proved exceptions without changing
formal NAV calculations or substituting zero. Both backends must complete the
same account/date dry-run, explicitly return the relevant `nav_result` key as
`null`, and contain no contradictory same-trial sources. Other mandatory metrics,
HTTP cases, coverage, differences and failure diagnostics remain strict. These
additional historical proofs qualify null permissions; ordinary non-null strict
comparisons retain their existing historical requirements.

- `pnl`: the actual latest pre-target NAV is unique, final and valid on both
  sides, dates and exact values agree, and the formal calculation produces null
  for a gap of more than one natural day. Frozen calendar evidence lists missing
  business dates and closed dates separately (`history_gap` versus
  `normal_market_closure`). The A date and a report's later history read are not
  substitutes for that actual calculation baseline.
- `ytd_pnl`: the complete actual history contains no row anywhere in the previous
  natural year, and the formal previous-year-end selection and annual PNL rule
  both produce null. A prior-year row on any date is an annual baseline; a bad,
  non-final or incomplete existing row cannot masquerade as absence. A current-year
  first row may still anchor `ytd_nav_change`, which remains mandatory, but never
  substitutes for the annual PNL baseline. Missing monthly PNL is not waived.

The trial's actual model and calculation inputs are observed only on its isolated
portfolio instance. Before any numeric fast path, one matching formal calculation
must explicitly supply both `exact_decimals` keys. For each metric, its formal
output, exact value, model and same-trial result sources must agree on null status.
A common model conversion cannot replace a formal null with zero or another
number; genuine numeric zero remains valid. A refusal also removes complete-cutover
coverage and leaves the actual exported shadow file ineligible.
Official per-account duplicate audits certify full row counts;
actual input count, unique dates, exact projected history, account and baseline
must agree. Equal truncated lists alone do not establish missing annual history.
`nav_null_refusals` preserves failures of these proofs. No live NAV workflow or
history is changed. Daily and annual permissions are evaluated independently.

Any use of either exception remains business-only, even if the stored portfolio
contains only the two selected accounts. Combined shadow output is bound as
ineligible while L2 is pending; after verification its binding contains the null
annotations and remains ineligible for complete cutover. Only an ordinary strict
successful run without exceptions can retain its previous full-storage qualifier.
Standalone shadow and the existing independent full-storage/T0 protections are
unchanged. CLI parity commands forward these annotations and coverage flags. A local
LX/SY-only integrity claim must use a newly constructed two-account sample (or
explicitly compare only those accounts); the unscoped L1 tool does not become an
account-filtered check. Existing full-storage backup/restore and mandatory gates
remain unchanged.

Full import, L1, integrity checks, consistent backup and empty-directory restore
retain **all** history, including HB. `coverage.complete_business_parity` identifies
all configured business accounts; a single-account run is a `partial_diagnostic`.
`coverage.complete_cutover_parity` additionally requires full storage account
coverage. A business shadow whose scope excludes historical stored accounts is
bound as partial and rejected by the full-storage cutover verifier
(`SCOPED_SHADOW_NOT_CUTOVER_READY`). A successful two-account run is therefore not
permission or sufficient evidence to switch the complete database. Where the
source retains HB, the cutover examples below require separate full-storage
acceptance; do not re-enable HB settlement or widen the business scope to bypass
that boundary.

Each `verify_l2_parity` run freezes option-close requests alongside quotes, FX,
calendar and clock for both HTTP valuation and daily NAV scenarios, across both
backends. Historical results are reused only for the same contract, fact date,
exact-code requirement and equivalent extra request conditions. Missing results
and request failures remain failures within that run; the original request
replays its first error even if an overlapping request subsequently succeeds.
Batch errors are not attributed to individual contracts; unrelated requests remain
independent. The cache is discarded after the run. Market-session, FX and price
validation still apply, and ordinary live valuation keeps its default behavior.


Full parity requires two distinct trading dates for L2 dual-scenario `daily-job`
verification (omitting either fails closed with `MISSING_NAV_SCENARIO_DATES`, and
retrying requires a new `--shadow-effects-out` path):

- `--existing-nav-date <EXISTING_YYYY-MM-DD>`: a trading date on which **every**
  account in `--accounts` already has a finalized NAV record (Scenario A).
- `--nav-date <CALCULABLE_YYYY-MM-DD>`: a **distinct** open trading date on which
  **none** of the accounts in `--accounts` has a finalized NAV record yet, so
  every account executes a full calculable non-skipped dry-run (Scenario B).

```bash
linux_agent_pm storage parity-check \
  --sqlite "${PM_MIGRATION_DIR}/portfolio-staging-initial.sqlite3" \
  --accounts lx,sy \
  --as-of-month YYYY-MM \
  --existing-nav-date <EXISTING_YYYY-MM-DD> \
  --nav-date <CALCULABLE_YYYY-MM-DD> \
  --shadow-effects-out "${PM_MIGRATION_DIR}/shadow-effects-initial.sqlite3" \
  --json
```

- Compares all 4 core tables row-by-row by `record_id` (`row_diff_count == 0`).
- Clones identical starting copies of `cash_flow_effects.sqlite3` and
  `pm_operation_state.sqlite3` to run equal `CashFlowEffectService.scan()` and
  `evaluate_cash_flow_fx_confirmation()` checks on both backends.
- Exercises all 13 OM `/api/v1/*` HTTP routes via FastAPI `TestClient` plus
  both existing-final and calculable non-skipped `daily-job --dry-run` scenarios.
- Scenario B must run after all required option markets have closed (US 16:15
  New York time; HK 16:30 Hong Kong time), with closing prices available and no
  finalized NAV for any selected account. `nav_precheck` reports this window;
  `nav_diagnostics` retains only sanitized stage/error categories and missing
  price counts. Neither changes the strict scenario comparison or price gates.
- One FX observation and one union of nonzero, non-option holdings quotes are
  prefetched for both backends. Existing quote timestamps and cached provenance
  remain intact; mixed observation batches continue to fail validation.
- `fx_confirmation_coverage` distinguishes `covered_valid` from zero foreign
  samples (`uncovered_zero_foreign_cash_flows`), incomplete/missing/stale
  confirmations (`unverified_invalid_confirmations`), and `parity_mismatch`.
  Equal missing confirmations do not establish coverage. Historical confirmation
  row counts must remain unchanged. Synthetic offline fixtures do not establish
  coverage of real production foreign flows.


### Phase 3: Short Maintenance Window Cutover (T0)

Choose an off-market, off-timer window (actual window duration depends on host
I/O and should be confirmed in a local drill before production cutover):

1. Record currently enabled units to `pre-cutover-units.json`, stop all PM
   timers (`portfolio-nav-daily.timer`, `portfolio-futu-evening.timer`,
   `portfolio-cash-flow-scan.timer`, `portfolio-quality-refresh.timer`,
   `portfolio-receipt-dispatch.timer`) and `portfolio-holdings-event-listener.service`,
   wait for oneshots to exit, gracefully stop `portfolio-management-api.service`,
   and set the Feishu Bitable base to read-only.
2. Run final post-freeze `import-feishu` and `parity-check` into **brand-new**
   paths outside `${PM_DATA_DIR}` (0 diff; never reuse the Phase 1/2 files, and
   supply distinct `--existing-nav-date` and `--nav-date` meeting the Phase 2
   all-account criteria):

```bash
linux_agent_pm storage import-feishu \
  --target "${PM_MIGRATION_DIR}/portfolio-staging-final.sqlite3" \
  --apply --confirm --json

linux_agent_pm storage parity-check \
  --sqlite "${PM_MIGRATION_DIR}/portfolio-staging-final.sqlite3" \
  --accounts lx,sy \
  --as-of-month YYYY-MM \
  --existing-nav-date <EXISTING_YYYY-MM-DD> \
  --nav-date <CALCULABLE_YYYY-MM-DD> \
  --shadow-effects-out "${PM_MIGRATION_DIR}/shadow-effects-final.sqlite3" \
  --json
```

3. Place `${PM_MIGRATION_DIR}/portfolio-staging-final.sqlite3` at
   `${PM_DATA_DIR}/portfolio.sqlite3` (`0600`, owned by `${PM_RUN_USER}`),
   remove stale `${PM_DATA_DIR}/quality/status.v1.json`, and update
   `/etc/portfolio-management/config.yaml` using **nested YAML mappings**
   (runtime `src.config` ignores flat dotted keys such as top-level
   `storage.backend:` or `service.backup_quiesce.enabled:`, and both installers
   reject them):

```yaml
storage:
  backend: sqlite
notifications:
  feishu:
    enabled: true        # set false if Feishu IM receipts are not needed
service:
  backup_quiesce:
    enabled: true        # required before enabling online portfolio-sqlite-backup.timer
```

   - In summary: set `storage.backend: sqlite` (keep `notifications.feishu.enabled: true`
     if Feishu IM receipts remain desired) and `service.backup_quiesce.enabled: true`
     (or set `PM_BACKUP_ONLINE_QUIESCE_ENABLED=true` in
     `/etc/portfolio-management/portfolio-management.env`) **before** starting
     `portfolio-management-api.service` when enabling the default `online`
     `portfolio-sqlite-backup.timer`; otherwise scheduled online backups fail
     closed with `ONLINE_QUIESCE_NOT_ENABLED` (and
     `install_linux.py --apply --enable-sqlite-backup-timer` refuses `online`
     mode until online quiesce is enabled, unless `--sqlite-backup-quiesce-mode maintenance`
     is explicitly chosen).
4. Under `host-quiesce.lock LOCK_EX`, check live-vs-shadow lag against the final
   shadow DB (aborts fail-closed in T0 if Feishu changed after the last formal
   scan), capture the immutable pre-cutover recovery set, complete pre-sampling
   read-only checks and close all live DB connections, capture
   `cutover_baseline.json` separating `recovery_set` (`manifest_sha256`) from
   `live_target_snapshot` (3 live DBs + `-wal`/`-shm` +
   `compensation_tasks.jsonl`), and execute the mandatory isolated T0
   `daily-job` dry-run rehearsal on a temporary copy of the recovery set. Pass
   `--rehearsal-nav-date <CALCULABLE_YYYY-MM-DD>` for an open trading day that
   is **not yet finalized** for any account in `--rehearsal-accounts` (omitting
   it may pick a default date that is already finalized and fail closed with
   `T0_REHEARSAL_FAILED` / `skipped_existing_nav`). When
   `notifications.feishu.enabled` remains `true`, run via `linux_agent_pm` so
   preflight/rehearsal receives the encrypted Agent credential without plaintext
   secrets:

```bash
linux_agent_pm storage cutover-baseline \
  --data-dir "${PM_DATA_DIR}" \
  --recovery-dir "${PM_MIGRATION_DIR}/pre-cutover-recovery" \
  --out "${PM_MIGRATION_DIR}/cutover_baseline.json" \
  --quiesce-mode maintenance \
  --shadow-effects-db "${PM_MIGRATION_DIR}/shadow-effects-final.sqlite3" \
  --rehearsal-accounts lx,sy \
  --rehearsal-nav-date <CALCULABLE_YYYY-MM-DD> \
  --json
```

5. Do not open any SQLite connection (not even `?mode=ro`) to the live target
   DBs between baseline capture and unfreeze. Run pure-filesystem pre-unfreeze
   verification as `${PM_RUN_USER}` with the same `PORTFOLIO_CONFIG_FILE`,
   `PM_DATA_DIR`, and `PM_MIGRATION_DIR` bound (no Agent credential required):

```bash
linux_service_pm storage verify-t0 \
  --baseline "${PM_MIGRATION_DIR}/cutover_baseline.json" \
  --json
```

6. If `verify-t0` passes, confirm `PORTFOLIO_CONFIG_FILE` and `PM_DATA_DIR`
   remain bound to the production paths, confirm `service.backup_quiesce.enabled: true`
   (or `PM_BACKUP_ONLINE_QUIESCE_ENABLED=true`) is saved before launching the
   API, refresh quality (`linux_agent_pm quality refresh --json` when Feishu
   notifications remain enabled, or `linux_service_pm quality refresh --json`
   when disabled), start `portfolio-management-api.service`, restore the
   previously enabled timers from `pre-cutover-units.json`, and enable
   `portfolio-sqlite-backup.timer` while keeping
   `portfolio-holdings-event-listener.service` stopped and disabled. The instant
   writes open, the deployment enters **T1**.
7. Immediately verify the first real online backup bundle and its `manifest.json`
   (confirming online quiesce coordination works end-to-end instead of failing
   with `ONLINE_QUIESCE_NOT_ENABLED`):

```bash
sudo systemctl start portfolio-sqlite-backup.service
systemctl status portfolio-sqlite-backup.service --no-pager

LATEST_BUNDLE="$(sudo -u "${PM_RUN_USER}" bash -c 'ls -1dt "$1"/backups/consistent-recovery-* | head -n 1' _ "${PM_DATA_DIR}")"
sudo -u "${PM_RUN_USER}" test -f "${LATEST_BUNDLE}/manifest.json"
MANIFEST_SHA="$(sudo -u "${PM_RUN_USER}" python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "${LATEST_BUNDLE}/manifest.json")"
linux_service_pm storage restore \
  --from "${LATEST_BUNDLE}" \
  --target-data-dir "${PM_MIGRATION_DIR}/verify-first-backup" \
  --expected-manifest-sha256 "${MANIFEST_SHA}" \
  --verify-only --json
```

### Phase 4: Strict T0/T1 Boundary & Honest Recovery

- **T0 (before opening writes)**: `live_target_snapshot` has zero byte drift;
  reverting `storage.backend: feishu`, restoring Feishu write permissions, and
  restarting the prior units is 100% lossless.
- **T1 (once writes open — irreversible)**: There is **no automatic write-back
  sync to Feishu**. Any write to any of the three local SQLite DBs (including
  FX confirmation in `pm_operation_state.sqlite3`, `record_only` confirmation in
  `cash_flow_effects.sqlite3`, or receipt dispatch) is T1.
  - **Application defect in T1**: keep the three live SQLite databases intact
    and roll back to the previous application Release tag compatible with the
    same SQLite schema version (or ship a forward hotfix).
  - **Storage corruption in T1**: restore the latest verified
    `consistent-recovery` bundle into an empty target directory as
    `${PM_RUN_USER}` via
    `linux_service_pm storage restore --from <bundle> --target-data-dir "${PM_DATA_DIR}" --expected-manifest-sha256 <MANIFEST_SHA256> --apply --confirm --json`
    (with `PORTFOLIO_CONFIG_FILE` and `PM_DATA_DIR` bound to the target
    deployment paths). Then verify deployment health and refresh quality under
    the matching credential boundary:
    - When `notifications.feishu.enabled` is `true` (Feishu IM notifications
      kept): run `linux_agent_pm config doctor --require-secure-feishu --json`
      and `linux_agent_pm quality refresh --json` so systemd injects
      `pm-feishu-agent-app-secret`.
    - When `notifications.feishu.enabled` is `false`: run
      `linux_service_pm config doctor --json` and
      `linux_service_pm quality refresh --json` (no Agent credential required).
    Finally, reconcile subsequent changes explicitly using
    `futu_sync_receipts`, `holding_audit_log`, and broker statements.
  - **T1 three-DB row-level audit diff** (troubleshooting/audit only; never used
    to classify T1 as T0; run as `${PM_RUN_USER}` with `PORTFOLIO_CONFIG_FILE`,
    `PM_DATA_DIR`, and `PM_MIGRATION_DIR` bound to the live deployment, without
    Agent credentials):

```bash
linux_service_pm storage diff-baseline \
  --baseline "${PM_MIGRATION_DIR}/cutover_baseline.json" \
  --json
```

Keep the Feishu Bitable base read-only for 14–30 days before archival.
