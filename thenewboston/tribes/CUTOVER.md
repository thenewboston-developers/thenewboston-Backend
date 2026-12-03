# Tribes country tournaments: local implementation and later cutover

This procedure is prepared, not executed in production. Both existing production
tournaments must finish unchanged through **Sunday, December 6, 2026, America/New_York**.
Do not deploy this replacement, change their rules or rosters, reset their data,
or interrupt their settlement before then. There is no staging environment.

The two local branches are `codex/tribes-504-countries`. Backend and frontend must
be released together after the cutover below. Keep the currently deployed code
and deployment artifacts available for settlement and rollback planning. Old
workers must never process the new game and new workers must never process the
old game.

## Local validation without production access

Use `scripts/tribes-local`, which starts Python with a scrubbed environment and
loads only `scripts/tribes_local_settings.py`. It uses the dedicated PostgreSQL
Unix socket `/tmp/tribes-504-local`, port `55404`, database `tribes_rehearsal`, user
`tribes_local`, an in-memory Celery broker/result backend, in-memory channels,
storage, cache and email, and no production credentials, payment keys or telemetry.
Do not use ordinary local settings or import a production dump.

To reproduce a disposable cluster (adjust the installed PostgreSQL binary path):

```sh
mkdir -p /tmp/tribes-504-local
/opt/homebrew/opt/postgresql@17/bin/initdb -D /tmp/tribes-504-local/postgres -U tribes_local -A trust
/opt/homebrew/opt/postgresql@17/bin/pg_ctl -D /tmp/tribes-504-local/postgres -l /tmp/tribes-504-local/postgres.log -o '-k /tmp/tribes-504-local -p 55404 -h ""' start
/opt/homebrew/opt/postgresql@17/bin/createdb -h /tmp/tribes-504-local -p 55404 -U tribes_local tribes_rehearsal
scripts/tribes-local -m pytest thenewboston/tribes/tests thenewboston/game_rewards/tests
scripts/tribes-local scripts/rehearse_tribes_transition.py
```

The rehearsal creates a separate random database and drops it in `finally`. It
first migrates to the real old Tribes `0008` schema; seeds three synthetic settled
tournaments, wallet movements, action and restart receipts, and unrelated user,
wallet and post data; migrates forward to `0009`; performs the transfer and reset
with retries; and applies the new plot schema. It checks all financial receipts
and unrelated data survive, the transfer happens once, and new-game enabling
works. It does not reverse migrations or erase migration history.

Observed rehearsal result: three old tournaments, 450 synthetic TNB transferred
once, six wallet movements, three action receipts and one restart receipt
preserved, wallet balance 9,550 unchanged, unrelated post preserved. Database
removed afterward. These are synthetic figures, not production balances.

Local validation on December 2, 2026:

- Backend Tribes, game rewards, wallet and product analytics regressions: **512 passed**;
  after analytics cleanup, **33 focused analytics tests passed** (overlapping coverage).
- Full frontend test suite: **1,980 passed across 182 suites**.
- Backend full-file pre-commit checks, Django system checks and
  `makemigrations --check --dry-run`: passed, with no missing migrations.
- Deployment-script unit tests: **9 passed**.
- Frontend ESLint/Prettier, TypeScript checks and optimized build: passed.
- The forward migration/transfer/reset rehearsal above passed with retries.

Manual local browser checks covered preview loading, authentication and draft
cancellation. No automated browser end-to-end suite or human balance playtest was run.
The world uses schematic five-degree geography; suggested costs, production and
weapon ranges still need playtesting. Frontend tests report an existing jsdom
limitation parsing an unchanged Messages `@container` rule; the build succeeds.
No production data, credentials, payments, queues or infrastructure were used.

## 1. Finish and reconcile the existing tournaments

Wait until **both actual tournament deadlines have passed**, every old production
job has caught up only through its deadline, and both old tournaments report
`finished`. Midnight Monday alone is not sufficient. Use the deployed old code's
normal sweep/settlement, never the replacement engine, to finish them.

Before freezing the game, retain an encrypted, access-controlled database backup
and an accounting export outside the database. Record deployed backend/frontend
and worker revisions, both tournament IDs and deadlines, and the operator/time.
Run the old deployed `verify_tribes` and retain its output. Review each final
`tournament_refund` and `buy_order_refund`, open-buy escrow refunds, cancelled land
claim refunds, and the equal remaining-treasury split including integer remainder.
Reconcile the wallet movement ledger against each tournament's deposited and
withdrawn totals, and wallet balances against the accounting export and unrelated
wallet transactions. A finished status by itself is not evidence of correct
individual payouts. Resolve discrepancies with the old code before proceeding.

Required terminal invariant for every tournament being retired:

```
treasury = outstanding buy escrow = outstanding land-claim escrow = 0
total_deposited - total_withdrawn = cumulative system_revenue
sum(positive MoneyEntry amounts) = total_deposited
-sum(negative MoneyEntry amounts) = total_withdrawn
```

The transfer uses existing cumulative `system_revenue` once per tournament.
Historical playtest restarts preserved that cumulative total; do not add their
snapshot revenue a second time. Prototype payments refunded by historical
migration `0002` are not fresh revenue and must not be funded again.

## 2. Freeze only Tribes and drain the old processors

At the ingress/router, block all Tribes actions, admin roster edits, uploads and
read endpoints that advance gameplay (`state` and `tournaments` included). Retain
a maintenance response. This boundary is necessary because already-deployed old
binaries do not know about the new database gate.

Disable only the `tasks.sweep_tribes` Beat entry. Inspect active, reserved and
scheduled Celery tasks on every worker. Record old Tribes task IDs, stop future
Tribes dispatch, and let running Tribes tasks finish. Revoke only identified
pending old Tribes tasks without terminating running workers. If workers consume
a shared queue, coordinate a rolling worker replacement that allows unrelated
jobs to finish or be acknowledged/redelivered normally. Confirm no old worker
can subsequently accept a Tribes task. A persisted Beat schedule can retain an
entry after configuration changes; inspect the effective schedule as well.
Suppress dispatch operationally while keeping the reviewed replacement artifact's
`tasks.sweep_tribes` configuration intact: `verify_tribes` checks that static
configuration, while the operator separately verifies the effective paused schedule.

**Do not purge a shared Celery queue, flush Redis, clear unrelated schedules, or
discard unrelated background jobs.** Keep unrelated APIs and workers available.
Freeze deployment automation during the remaining manual boundary.

## 3. Install the accounting boundary and transfer revenue

Use the reviewed replacement backend artifact for maintenance commands only,
with Tribes ingress and old processing still blocked. Do not start new workers.
Apply just the additive accounting migration first:

```sh
python -m thenewboston.manage migrate tribes 0009_accounting_transition
python -m thenewboston.manage tribes_cutover pause --apply
python -m thenewboston.manage tribes_cutover inspect
```

Migration `0009` only adds receipt tables, a retirement timestamp and a **closed**
Tribes gate; it neither moves funds nor changes gameplay. `pause` takes an
exclusive Tribes advisory lock to drain replacement-code transactions and closes
writes and processing. This gate does not replace draining old binaries above.

Review the inspect output against step 1. Explicitly list **all historical and
current settled tournaments**, using the actual reviewed IDs below (the examples
`1` and `2` are placeholders, not an instruction to assume those are the only rows):

```sh
python -m thenewboston.manage tribes_cutover transfer --tournament 1 --tournament 2
python -m thenewboston.manage tribes_cutover transfer --tournament 1 --tournament 2 --apply
python -m thenewboston.manage tribes_cutover inspect
```

The first command is a dry run and is also available before the cutover date.
Applying historical transfers requires the closed Tribes gate and refuses to run
before December 7 at 05:00 UTC. The applied operation locks tournaments then the
shared rewards fund, verifies settlement and currencies, and atomically adds the
revenue to `GameFund.balance` and `total_deposited`. It does not charge a wallet.
`TournamentRevenueTransfer` identifies the tournament as the source, stores its
original gross totals, every wallet movement's ID/owner/currency/amount/reason/time,
and an SHA-256 checksum. Its one-to-one tournament constraint makes reruns safe,
including zero-revenue tournaments. It is distinct from `GameFundDeposit`, which
continues to represent player donations.

Retain an external export of transfer receipts, `MoneyEntry`, `ActionReceipt`,
`TournamentRestart`, tournament source totals and the reviewed payout report
before clearing gameplay. Compare fund before/after totals: the increase must
equal only newly transferred revenue. Existing donations and reward payments
remain independently accounted for.

## 4. Explicitly retire gameplay and finish forward migrations

Choose and record one stable operation UUID. Use it unchanged for retries. Include
every non-retired tournament explicitly; omitted, added, active, unsettled or
untransferred tournaments cause the reset to fail without deleting anything.
The reset also refuses to run before December 7 at 05:00 UTC, the end of Sunday
in America/New_York.

```sh
python -m thenewboston.manage tribes_cutover reset --operation-key YOUR_RECORDED_UUID --tournament 1 --tournament 2
python -m thenewboston.manage tribes_cutover reset --operation-key YOUR_RECORDED_UUID --tournament 1 --tournament 2 --apply
python -m thenewboston.manage migrate
python -m thenewboston.manage verify_tribes
```

The reset deletes only those tournaments' gameplay activity, membership,
diplomacy read positions, plot deltas, Tribes mention notifications for those IDs,
and queued/player analytics identity contexts, clears their obsolete JSON state, and
marks their retained Tournament accounting rows retired. It preserves users,
wallets, unrelated application data, source totals, MoneyEntry, ActionReceipt,
TournamentRestart, rewards receipts, historical analytics events, unrelated
notifications and `django_migrations`. A `TribesTransition`
receipt records the source IDs/checksums and outcome. Retired tournament state is
not converted into country gameplay and is not exposed in the new tournament UI.

There is no `migrate tribes zero`, table-wide flush, migration-history deletion,
or reverse invocation of irreversible old migrations. Do not run the removed
playtest restart/top-up workflow.

## 5. Release matching applications, verify, then enable

Deploy the reviewed matching backend, frontend and worker revisions, with the
Tribes gate and ingress still closed. All worker processes must use the new
revision before re-enabling the Tribes Beat entry. Recheck the effective queue and
schedule for stale old Tribes tasks. Run `verify_tribes`, inspect the recorded
transfers/reset, and confirm the public game-fund total and preserved wallet
balances. Validate read-only health and loaded assets; confirm frontend, backend
and workers share the reviewed API contract. Keep other background jobs running.

After verification and operator sign-off:

```sh
python -m thenewboston.manage tribes_cutover enable --apply
```

Restore Tribes ingress and its Beat schedule, create a new country tournament,
assign starting members to their real countries before the first election, and
verify the new world/tiles, roster and election schedule. Do not recreate the old
state, run old workers, or charge test payments against production wallets.
Observe initial sweeps, action receipts and accounting verification before
allowing ordinary new tournament activity.

## Failure and rollback boundaries

Every transfer and reset commits atomically and is idempotent; retain its original
IDs and retry after resolving the error. Leave the gate closed on any mismatch.
Before resetting, the old artifact and old gameplay remain recoverable, but a
completed fund transfer must not be replayed or undone by changing totals. After
reset, never point old binaries at the new database. Recover by forward repair,
or a coordinated full backup restore reviewed against all unrelated activity
since that backup. A whole-database restore can discard unrelated user or wallet
transactions; it is not an automatic rollback. Accounting receipts must remain
available for reconciliation even when gameplay is disposable.
