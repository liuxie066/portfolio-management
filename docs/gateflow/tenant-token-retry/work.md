# Tenant token transient transport retry

## Goal confirmation and scope

User-authorized handoff (2026-12-04): fix transient tenant-token network failures
that abort cash-flow scans, create a small issue, independently review the plan,
implement/test/review, deliver via PR and same-head CI to main, safely synchronize
the primary checkout. No release, version change, deployment, production access,
configuration/credential changes, business messages or adjacent-project work.
The supplied 17:15 ReadTimeout / 17:30 recovery is incident context, not a newly
verified production observation. Goal is already confirmed; no open scope question.

Baseline: `05f8d6055a8e673bd5bcde0d45eff4caab059786`, refreshed origin/main equals
HEAD; clean isolated `cindy/zealous-kapitsa`. Primary main initially equals baseline.
First recorded execution time: 2026-12-04T20:26:53+0800 (system clock; request
receipt/start time before this record is unknown).

## Plan (one implementation slice)

Root cause: `FeishuClient._request` obtains headers before its business HTTP
attempt. `_get_tenant_token` posts only once, so a transport error propagates
before cash-flow storage can read its first page. The business retry loop does
not catch/retry failed token acquisition. Own the fix in `_get_tenant_token`.

- At most three token HTTP attempts, with 0.5 s then 1 s backoff. Retry Requests
  Timeout/ConnectionError, excluding SSLError and ProxyError (potential certificate
  or proxy configuration failures). This includes the existing wrapped urllib3
  ReadTimeoutError body timeout. Bounded connection failures may include an outage
  that persists; the third failure is propagated, never converted to success.
- No retry of HTTP statuses, JSON/schema errors, credential/business rejections
  or missing credentials. No generic HTTP framework/configuration/new session.
- Keep the existing transports: requests.post without deadline, zero-adapter-retry
  _deadline_session with deadline. Preserve exhausted exception identity without
  deadline; with deadline preserve existing timeout-to-FeishuReadTimeout('token')
  conversion/cause and ordinary ConnectionError propagation.
- Reuse sleep_with_deadline; refuse a backoff that consumes remaining budget,
  check budget again before each HTTP attempt, and preserve late-response rejection.
  Budget exhaustion during token retry remains FeishuReadTimeout at stage token.
- Keep both cache checks, lock ownership/release, credential checks and successful
  cache publication in place. Do not publish a token on any failed attempt or
  after deadline. No new logs containing request payloads, credentials or tokens.

### Attempt/time accounting

Default configured connect/read limits are 5/30 seconds. Three attempts plus
1.5 seconds backoff gives a nominal socket-budget envelope of 106.5 seconds
(three read-timeout-only attempts about 91.5 seconds). This is NOT a strict
wall-clock ceiling: Requests does not bound DNS, multiple resolved addresses,
trickling bodies or non-deadline lock contention. Keep that pre-existing boundary.
With a deadline, all attempts/waits share its remaining monotonic budget and
late results are rejected; no fresh budget per retry.

Business _request may try four times on supported throttling. Once token fetch
succeeds it is cached, so those attempts normally reuse the one token acquisition
(at most three token posts), rather than multiplying retries by four. If token
acquisition exhausts, no business request is sent. Separate later calls/expired
tokens can initiate new acquisitions. Existing business adapter retry behavior
and scan scheduling remain unchanged; no whole-scan time guarantee is introduced.

### Validation and docs

Before implementation add a regression that fails on the baseline for a mocked
ReadTimeout followed by success. Use mocked transport and virtual time throughout
new tests: no real Feishu calls or backoff waits. Cover recovery (both transports,
including wrapped body timeout), exact attempts/delays on exhaustion, permanent
failures, insufficient/expired deadline, recalculated budget, successful caching,
late results, contended token DCL and no outer-loop amplification. Reuse existing
deadline and token tests, updating only assertions legitimately changed by retries.

Run focused token/client/deadline/throttling tests, then mandatory Python 3.12
`pytest tests -q`, compileall, Ruff, `scripts.export_om_openapi --check`, and
`git diff --check`. Document retry behavior/limits in docs/runbook.md; README
positioning/entry points are unaffected. Independent full Deepreview follows
implementation; fix/re-review only real findings.

## Controller decision and gates

Plan scope check: sufficient, one slice; independent planreview explicitly required.
Independent planreview: pass, no material findings;
`docs/reviews/plan-review-20261204-202859.md` (local gitignored review artifact).
Controller accepts its evidence and conclusion. Issue: #113.

## Implementation and validation

Implemented one local retry loop in `_get_tenant_token`; response decoding stays
outside it. Existing transports, cache publication/expiry anchor and lock are
unchanged. Deadline backoff failure retains token stage and the transport cause.
Runbook now explains attempts, nominal timing and the existing wall-clock limits.
README scope/entry points unchanged; no LESSONS entry is needed for a new rule
already enforced by focused regression tests.

Baseline reproduction: mocked ReadTimeout then successful response aborted after
one POST with no cached token. New recovery tests against unchanged source:
8 failed as expected (both transports, read/connect/wrapped body timeouts).
After implementation, focused client/token/deadline/throttling suite: 231 passed
in 2.03s; two late-after-recovery parameter cases were subsequently added and
are included in the full suite. Initial focused run exposed test response.close
fixture setup and old single-attempt assertions; fixed tests, not production
behavior, then the suite passed.

Python 3.12.13 venv uses preinstalled system site packages; pip check passed.
Compileall, required Ruff, changed-test Ruff, OpenAPI drift and diff whitespace
checks passed. Full pytest: **2318 passed in 24.19s**, exit 0; log
`.data/tenant-token-retry/pytest.log`. Required commands used the `.venv/bin/python`
3.12.13 interpreter: `-m pytest tests -q`, `-X pycache_prefix=/tmp/pm_pycache
-m compileall src skill_api.py scripts/pm.py scripts/publish_daily_report.py`,
`-m ruff check src skill_api.py scripts/pm.py scripts/publish_daily_report.py`,
and `-m scripts.export_om_openapi --check`; `git diff --check` also passed.

Independent complete code review: **pass**, no material findings,
`docs/reviews/code-review-20261204-203400.md` (local gitignored review artifact).
Controller checked the final source/tests and accepts the review. The source,
test and runbook hashes match the reviewed versions; only this bookkeeping was
updated afterwards. No fix/re-review is needed. No accepted unresolved finding.
Current gate / next entry: ready-to-open-draft-PR, then identity/diff/CI check,
closeout and the already authorized merge/main synchronization.
Delivery receipts will be retained locally and in issue/PR closeout; no extra
source commit is needed solely to record subsequent remote receipts.

## Residual risks / uncovered areas

- Transient token transport failure: fixed in current slice, verified by the full
  suite and independent review; owner: this work unit. Sustained outage still fails after the
  cap by design; automated retries do not prove upstream availability.
- No new scope risk requiring another work unit. DNS/trickle wall-clock limits
  and production recovery are existing boundaries, documented above; production
  verification is outside authorization, not claimed by offline tests.
