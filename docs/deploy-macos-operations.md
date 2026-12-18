# macOS LaunchAgent operations

The [macOS design](deploy-macos.md) owns the deployment decisions. This page is the implementation's command checklist. All jobs run only in the logged-in user's `gui/$UID` domain. Generating plists does not load them.

## Prepare and inspect

Extract the verified Release runtime archive into a stable directory at `~/.portfolio-management/current` (or explicitly use a full Git checkout for development), use Python 3.12, and a non-secret `~/.portfolio-management/config.yaml`. Give the state and log directories mode `0700`; give the config mode `0600`. Create `~/.portfolio-management/reports` and `~/Library/LaunchAgents` under the same user. Do not point a job at a removable `/Volumes` checkout.

```bash
cd "$HOME/.portfolio-management/current"
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install 'futu_api==10.6.6608'
.venv/bin/python -c 'import futu; print(futu.__version__)'
.venv/bin/python scripts/install_macos.py --plan
```

The package pin matches the SDK seen in the design investigation; verify compatibility with the target Mac and record the version in the deployment evidence. `requirements.txt` alone does not install it. An import in a global Python does not satisfy this gate.

The installer also requires an existing, user-owned login Keychain file. It pins that file in every plist. Create generic-password items in that **same** file with service `com.liuxie.portfolio-management` and accounts `pm-feishu-agent-app-secret`, `pm-feishu-listener-app-secret` (Feishu backend only), `pm-quality-read-token`, and—when enabling the optional Lynx API—`pm-lynx-api-token` (plus optional `pm-lynx-api-secondary-token`, `pm-lynx-api-read-token`, `pm-lynx-api-read-secondary-token`). Use `/usr/bin/security add-generic-password` interactively: put `-w` last so it prompts, and test the exact argument order with a disposable item first. Never put a secret in argv, an environment variable, a YAML file, a plist, or this runbook. Do not use `-A`. Grant access interactively to the intended executable, then prove noninteractive access from the LaunchAgent. This Keychain trust decision applies to the logged-in user and does not give Linux-style per-service isolation. `install_macos.py` fails closed if plaintext Feishu secrets or any Lynx token key (`token`, `secondary_token`, `read_token`, `read_secondary_token`, `tokens`, `read_tokens`, including empty string or empty list placeholders) appear in `config.yaml`—remove those keys completely from YAML so Keychain resolution does not fail with `insecure_secret_source`.

The non-secret config must include explicit Agent/Listener IDs, table references, `quality.accounts`, and `futu.profiles.lx`/`.sy`. Because `./pm` in an interactive terminal does not inherit LaunchAgent environment variables, export `PORTFOLIO_CONFIG_FILE="$HOME/.portfolio-management/config.yaml"`, `PM_DATA_DIR="$HOME/.portfolio-management/.data"`, and `PM_REPORTS_DIR="$HOME/.portfolio-management/reports"` before running interactive `./pm` commands from `~/.portfolio-management/current`. Use `./pm config doctor --require-secure-feishu --json` to inspect the full Feishu setup (or `./pm config doctor --json` for SQLite with Feishu notifications disabled), `./pm config quality-preflight --json` for only the quality token and scope, and `./pm config futu-preflight --json` for SDK, account mappings and OpenD login readiness. The Futu command queries OpenD read-only; success requires `READY`, `qot_logined`, and `trd_logined` for each configured endpoint. Its exit status is the gate. `config doctor --require-futu` remains useful supplementary diagnostics; its SDK warning is not a hard error.

Set the Mac system timezone to Asia/Shanghai before timed jobs. The `TZ` process environment does not change launchd's trigger clock. Verify the intended account/Base is isolated from any existing writer, or complete a separate single-writer cutover plan.

## Install and verify preflights

```bash
cd "$HOME/.portfolio-management/current"
.venv/bin/python scripts/install_macos.py --plan
.venv/bin/python scripts/install_macos.py --apply
```

`--apply` writes eleven user-owned `0600` plists (including `com.liuxie.portfolio-management.sqlite-backup`, scheduled daily at 03:30 via `/usr/bin/lockf` + `scripts/portfolio_scheduled_job.sh sqlite-backup` with `PM_BACKUP_QUIESCE_MODE=online` and `PM_BACKUP_TIMEOUT=30`) and loads none. Review the JSON for paths, labels and arguments. Keep `preflight`, `quality-preflight`, and `futu-preflight` separate from consumers; none has an automatic trigger. Example for one preflight, repeated for the other two:

```bash
label=com.liuxie.portfolio-management.preflight
plist="$HOME/Library/LaunchAgents/$label.plist"
launchctl bootstrap "gui/$UID" "$plist"
launchctl print "gui/$UID/$label"
launchctl kickstart -p "gui/$UID/$label"
launchctl print "gui/$UID/$label"
```

Record the prior run count and timestamp before `kickstart`. The kickstart PID must finish, the count must increase, and the new exit status and timestamped redacted log must match this invocation. A successful `bootstrap` or `kickstart` request is insufficient. Treat `launchctl print` as operator diagnostics, not a stable parser API. If any preflight prompts, times out, or exits nonzero, leave its consumers unloaded. A failed quality check blocks acceptance of `/quality/status`; a failed Futu check blocks all financial write timers.

## Activate and recover

Activation is a separate service-change decision. First use a read-only business dry run and verify OpenD, clock, Keychain, and account mapping. If another host targets the same accounts/Base, stop its overlapping timers/listener, verify they stopped and no invocation remains, then load the Mac jobs. Enable API, quality refresh, financial write timers, and Feishu listener independently. The listener also needs its existing subscription and canary process. `launchctl bootstrap "gui/$UID" <plist>` loads one job; `launchctl bootout "gui/$UID" <plist>` unloads one job without deleting state. Observe `launchctl print`, the private logs, API `/health`, and role-specific business evidence. `/health` alone says nothing about Keychain token access.

Sleep can coalesce calendar wakeups; power-off and logout can miss runs. There is no automatic replay. Inspect durable receipts and duplicate NAV records before any separately authorized recovery write. A native `lockf` conflict is a skipped invocation. On failure, inspect the redacted log, repair the cause, rerun the affected preflight, and explicitly reload only the affected job. To roll back assets, unload affected jobs and restore earlier plists; preserve Keychain items, inbox, outbox, SQLite and NAV state. Rotation changes the exact Keychain item, then reruns its preflight before any separately authorized consumer restart.

## Local SQLite Mode & Cloud-to-Mac Consistent Recovery Takeover

When running `storage.backend: sqlite` locally on macOS (without Feishu Bitable), `install_macos.py` renders the `preflight` LaunchAgent to run `pm config doctor` directly (passing `--require-secure-feishu` only when `notifications.feishu.enabled: true`) and skips the Feishu-only `pm events status` check.

Interactive `./pm` calls do **not** inherit LaunchAgent `EnvironmentVariables`. Always bind the exact non-secret service paths in the shell before running cold-start, restore, verification, or quality refresh commands:

```bash
export PORTFOLIO_CONFIG_FILE="$HOME/.portfolio-management/config.yaml"
export PM_DATA_DIR="$HOME/.portfolio-management/.data"
export PM_REPORTS_DIR="$HOME/.portfolio-management/reports"
```

- **Cold start (brand-new ledger)**: set `storage.backend: sqlite` and `cash_flow.effects.cutover_date` in `"$PORTFOLIO_CONFIG_FILE"`, then initialize the empty `"$PM_DATA_DIR"`:

```bash
export PORTFOLIO_CONFIG_FILE="$HOME/.portfolio-management/config.yaml"
export PM_DATA_DIR="$HOME/.portfolio-management/.data"
export PM_REPORTS_DIR="$HOME/.portfolio-management/reports"

./pm storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm --json
./pm config doctor --json
```

- **Seamless continuation from a Linux cloud host**: never copy a standalone `portfolio.sqlite3` file (`pm storage export-readonly` is read-only/cold-import only). Capture a verified `consistent-recovery` bundle on the source host, transfer it to the Mac, bind the target deployment config/data paths (and `FUTU_MMF_FUNDING_DIR` if configured), verify and restore into the **empty** `"$PM_DATA_DIR"`, confirm `config doctor` points at that exact config and restored SQLite DB, and then regenerate quality status:

```bash
export PORTFOLIO_CONFIG_FILE="$HOME/.portfolio-management/config.yaml"
export PM_DATA_DIR="$HOME/.portfolio-management/.data"
export PM_REPORTS_DIR="$HOME/.portfolio-management/reports"
# Optional: export FUTU_MMF_FUNDING_DIR="$HOME/.portfolio-management/mmf"

./pm storage restore \
  --from /path/to/consistent-recovery-bundle \
  --target-data-dir "$PM_DATA_DIR" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --verify-only --json

./pm storage restore \
  --from /path/to/consistent-recovery-bundle \
  --target-data-dir "$PM_DATA_DIR" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --apply --confirm --json

# Confirm config_file and sqlite_db_path match the restored target directory before refreshing:
./pm config doctor --json
./pm quality refresh --json
```

- Keep `com.liuxie.portfolio-management.events` unloaded on SQLite (`pm events listen` is rejected with `FEISHU_BACKEND_REQUIRED`). Set `service.backup_quiesce.enabled: true` before loading `com.liuxie.portfolio-management.sqlite-backup` so scheduled online backups coordinate cleanly with the local API and `host-quiesce.lock`.

### Scheduled NAV scope

The shared `scripts/portfolio_scheduled_job.sh` morning and morning-resume paths
settle only `lx,sy`. Normal morning still syncs both Futu accounts and blocks the
whole NAV group if either sync fails; resume uses already confirmed captures.
`nav.accounts` defaults to `[lx, sy]` without a runtime config migration. HB history
is retained and queryable. Custom deployments must explicitly configure their
business account scope. This code change does not modify installed schedules or
activate a new release; those require a separately authorized upgrade.
