# Developer marketplace

Members post software bounties with a fixed TNB reward, developers apply, the creator selects one, and the reward is
paid from escrow when the creator approves the delivered work. It is the `thenewboston.marketplace` app; the API is
under `/api/marketplace`.

## MVP scope

Implemented:

- One creator, one fixed reward and one selected developer per bounty. Many applications.
- The whole reward is reserved from the creator's TNB wallet when the bounty is published, and paid in full when the
  work is approved. No fees, partial payments, auctions or external payments. No TNB is minted.
- Drafts (private, unfunded), publishing, applications, selection, submissions with revision requests, approval,
  cancellation, abandonment, disputes resolved by staff, and expiry.
- Notifications for every step that concerns another member, streamed over the existing notification socket.
- A public record per member read from the settlement receipts (`/api/marketplace/contributors/{user_id}`).
- A read-only reconciliation command and a Django admin moderation page.

Not in the MVP (proposed follow-ups): milestones or partial payouts, multiple developers, currencies other than TNB,
platform fees, editing published bounties, ratings or reviews, showing the contributor record on profile pages,
product analytics events, dispute evidence uploads, and automatic GitHub pull request checks.

## Lifecycle

| From | To | Who | Money |
| --- | --- | --- | --- |
| draft | open | creator: `publish` | reward debited from creator into escrow |
| draft | cancelled | creator: `cancel` | none |
| open | in_progress | creator: `applications/{id}/accept` | stays in escrow |
| open | cancelled | creator: `cancel` | refunded to creator |
| open | expired | system, `SELECTION_PERIOD` (7 days) after the application deadline | refunded to creator |
| in_progress | submitted | developer: `submit` | stays in escrow |
| in_progress | cancelled | developer: `abandon` (only before anything was submitted) | refunded to creator |
| submitted | revision_requested | creator: `request-revision` (at most 5 times) | stays in escrow |
| revision_requested | submitted | developer: `submit` | stays in escrow |
| submitted | completed | creator: `approve` | paid to developer |
| in_progress, submitted, revision_requested | disputed | creator or developer: `dispute`, or the system on a timeout | frozen in escrow |
| disputed | completed | staff: release | paid to developer |
| disputed | cancelled | staff: refund | refunded to creator |

`completed`, `cancelled` and `expired` are final. `services.ALLOWED_TRANSITIONS` is the authoritative table; every
transition goes through a function in `services.py` and records a `BountyEvent` (previous and new status, actor, time,
metadata such as the reason, and the ledger entry when money moved). `status` cannot be written through any endpoint:
unknown and protected fields are rejected with 400.

Once published, a bounty's terms cannot be edited. When a developer is selected, the reward, acceptance criteria and
work deadline they accepted are also copied into the `developer_selected` event for dispute review.

The creator cannot cancel once a developer is selected, and the system never refunds or pays assigned work on its own.

### Deadlines

- `application_deadline`: 1 hour to 90 days after creation and publication. New applications stop at the deadline.
- Selection: the creator may still select a developer for 7 days after the application deadline. Then the bounty expires
  and the reward is refunded.
- `work_deadline`: fixed at selection, `assigned_at + work_duration_days` (1 to 180 days). Late submissions are allowed.
- Work in progress that is 7 days past its deadline, a revision not delivered within 7 days of the request (or the work
  deadline, if later) plus 7 days, and submitted work the creator has not reviewed within 14 days, are sent to staff as a
  dispute (`opened_by` empty). Funds stay in escrow until staff decide.

Each of these is stored as `Bounty.timeout_at`. The Celery Beat task `tasks.sweep_marketplace_bounties` runs every
minute, handles at most 100 due bounties oldest first, and processes each in its own locked transaction, so overlapping
runs and retries are harmless.

## Escrow and receipts

- `BountyLedgerEntry`: a permanent receipt per movement: `funding` (creator's wallet to escrow), `payout` (escrow to
  developer) or `refund` (escrow to creator), with the wallet, positive amount and actor.
- `BountyEscrow`: the reward a bounty holds. It is created in the same transaction as, and points at, its funding
  receipt, and points at its settlement receipt once released or refunded.

Database constraints enforce:

- one funding receipt per bounty, and at most one settlement receipt (`payout` or `refund`, never both);
- escrow is `held` exactly when it has no settlement receipt, and cannot exist without a funding receipt;
- amounts from 1 to 1,000,000,000 TNB, the same cap as game stakes, far inside the frontend's safe integer range;
- one accepted application per bounty and one active application per member and bounty;
- a selected developer is never the creator; statuses that need a developer, deadline, publication time, closing time
  or timeout have one.

Wallet balances are unsigned columns, so no debit can make one negative. Invariants that span tables (a funded status
holds escrow, a final status holds none, the funding receipt debited the creator, totals balance) are checked by:

```bash
poetry run python -m thenewboston.manage reconcile_marketplace_escrow
```

It reads one consistent snapshot, prints every problem and exits with status 1 if there is any. It never repairs
anything: inconsistencies are for a person to investigate.

### Locking

Every mutation locks rows in this order, and nothing locks them in another:

1. the bounty (`SELECT ... FOR UPDATE`)
2. its applications, when the transition decides them
3. its escrow
4. one wallet, last

All transitions of a bounty are therefore serialized on its row. A transition touches at most one wallet, and exchange
orders, game stakes, the game fund and transfers also lock a wallet row before changing its balance, so marketplace
debits and other spending of the same wallet are serialized by the database and cannot overdraw it. (Saving a wallet
also takes the exchange's `OrderProcessingLock` row lock, exactly as every other wallet change does.) Redis locks,
signals and the frontend play no part in correctness.

### Idempotency

Every transition request carries:

- `request_id`: a UUID the client creates once per user intent and reuses when retrying. The event stores it with a
  SHA-256 fingerprint of the action, bounty and payload. A retry returns the bounty as it is now, with status 200, and
  changes nothing. The same ID with a different action, bounty or payload is a `409 request_id_conflict`.
- `expected_version`: the `version` of the bounty the client saw. Any transition increments it, so a request built on a
  stale screen is a `409 stale_version`, and a second approval of the same work cannot pay twice.

Creating a draft and applying are made idempotent by a unique `(member, request_id)` on the row. A unique constraint
that fires because a concurrent request won is answered with 409 and nothing of the losing request is kept.

Wallet and notification updates are streamed only after the transaction commits, and a streaming failure is logged
without affecting the committed payment. A notification that cannot be saved is skipped in a savepoint for the same
reason.

## API

All paths are under `/api/marketplace`, without trailing slashes. Mutations require authentication (401 otherwise).
Lists are paginated with `page` and `page_size` (at most 50).

| Method and path | Who | Notes |
| --- | --- | --- |
| `GET bounties` | anyone | Published bounties, open only unless `status` is given. Filters: `search` (title and description), `category`, `skill` (comma separated, all required), `difficulty`, `status`, `reward_min`, `reward_max`, `creator`. `ordering`: `reward`, `created_date`, `application_deadline`, `published_at`, each optionally prefixed with `-`. |
| `POST bounties` | member | Create a draft. Body: `request_id` plus the fields below. |
| `GET bounties/{id}` | anyone; drafts only their creator and staff | Includes `escrow`, `version`, `permitted_actions` for the viewer, and `viewer_application`. Submissions and the dispute are only shown to the creator, the developer and staff. |
| `PATCH bounties/{id}` | creator, drafts only | Any of the draft fields. |
| `POST bounties/{id}/publish` | creator | `request_id`, `expected_version`. 400 `insufficient_balance` or `no_wallet`; 503 `publishing_paused`. |
| `POST bounties/{id}/cancel` | creator, draft or open | `request_id`, `expected_version`, optional `reason`. |
| `POST bounties/{id}/apply` | member other than the creator | `request_id`, `proposal`, optional `experience`, up to 3 https `links`, `estimated_days`. 201 with the application. |
| `GET bounties/{id}/applications` | member | All applications for the creator and staff; only their own for anyone else. Filter `status`. |
| `POST bounties/{id}/applications/{application_id}/accept` | creator | `request_id`, `expected_version`. Other pending applications are declined. |
| `POST bounties/{id}/applications/{application_id}/reject` | creator | |
| `POST bounties/{id}/applications/{application_id}/withdraw` | applicant, pending only | |
| `POST bounties/{id}/submit` | developer | `request_id`, `expected_version`, `summary`, `pull_request_url` (a GitHub pull request), up to 5 https `deliverable_urls`, optional `testing_notes`, `instructions`. |
| `POST bounties/{id}/request-revision` | creator | `request_id`, `expected_version`, `feedback`. |
| `POST bounties/{id}/approve` | creator | `request_id`, `expected_version`. Pays the developer in the same transaction. |
| `POST bounties/{id}/abandon` | developer, before submitting | `request_id`, `expected_version`, optional `reason`. Refunds the creator. |
| `POST bounties/{id}/dispute` | creator or developer | `request_id`, `expected_version`, `reason`. |
| `GET bounties/{id}/events` | creator, developer, staff | The audit trail. |
| `GET my-bounties`, `GET my-work` | member | Bounties they created (drafts included) or work on. Filter `status`. |
| `GET my-applications` | member | Their applications with a bounty summary. Filter `status`. |
| `GET my-earnings` | member | Their payout receipts. |
| `GET my-summary` | member | Counts by status, outstanding escrow, total funded and earned, for dashboards. |
| `GET contributors/{user_id}` | anyone | Completed bounties, TNB earned, bounties funded and paid out, recent contributions. |

Draft fields: `title` (120), `description` (Markdown, 20,000), `acceptance_criteria` (10,000),
`additional_instructions` (5,000), `category`, `difficulty`, `skills` (up to 10 tags, normalized to lowercase),
`repository_url` and `issue_url` (optional GitHub links), `reward` (whole TNB, 1 to 1,000,000,000),
`application_deadline`, `work_duration_days`.

Errors use the project format: field errors as `{"field": [{"message", "code"}]}`, other validation errors as
`[{"message", "code"}]`, and 403, 404, 409 and 503 as `{"message", "code"}`.

Example:

```bash
API=http://localhost:8000/api/marketplace
AUTH="Authorization: Bearer $TOKEN"
curl -s -X POST "$API/bounties" -H "$AUTH" -H 'Content-Type: application/json' -d '{
  "request_id": "6f1c1f1e-55b8-4d7c-9a3e-0f6d0f1e2a10",
  "title": "Add dark mode to the wallet page",
  "description": "The wallet page ignores the **theme** setting.",
  "acceptance_criteria": "- Follows the theme\n- Has tests",
  "category": "frontend", "difficulty": "intermediate", "skills": ["react", "typescript"],
  "reward": 250, "application_deadline": "2027-01-15T12:00:00Z", "work_duration_days": 10
}'
# => 201 {"id": 1, "status": "draft", "version": 1, "escrow": null, "permitted_actions": ["edit", "publish", "cancel"], ...}
curl -s -X POST "$API/bounties/1/publish" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"request_id": "0b9f3c55-8f4e-4b55-8c0f-5d5b2b2b9a01", "expected_version": 1}'
# => 200 {"status": "open", "version": 2, "escrow": {"amount": 250, "status": "held", "outstanding_amount": 250, ...}, ...}
```

## Permissions

| Action | Guest | Member | Applicant | Creator | Developer | Staff with `resolve_bountydispute` |
| --- | --- | --- | --- | --- | --- | --- |
| Browse published bounties | yes | yes | yes | yes | yes | yes |
| See drafts | | | | own | | yes (admin) |
| Create, edit, publish, cancel | | own | | yes | | |
| Apply | | yes | | no | | |
| See applications | | own | own | all | | yes |
| Select, reject applicant | | | | yes | | |
| Withdraw application | | | own, pending | | | |
| Submit work, abandon | | | | | yes | |
| Request revision, approve | | | | yes | | |
| Open dispute | | | | yes | yes | |
| See submissions, dispute, history | | | | yes | yes | yes |
| Resolve dispute | | | | | | yes, unless a party to it |

Everything is enforced on the server. The `permitted_actions` field only helps the interface show the right buttons.

## Disputes and moderation

Either party can open a dispute while a developer is selected; the system opens one when work stalls. The reward stays
in escrow until staff resolve it in Django admin under **Marketplace > Bounty disputes > Resolve**. The page shows the
bounty, the terms the developer accepted, every submission, and escrow, and requires a choice to release or refund and a
written reason. It calls `services.resolve_dispute`, the same settlement code as an approval, which requires an active
staff member with the `marketplace.resolve_bountydispute` permission who is neither the creator nor the developer. The
form carries a request ID, so submitting it twice resolves once. Both parties are notified; the staff member is not
named to them.

Grant moderators the view permissions for the marketplace models and the resolve permission, for example through a
"Marketplace moderators" group. Bounties, escrow, receipts and events cannot be added, changed or deleted in the admin.

User accounts cannot be deleted through the API. All marketplace foreign keys to users, wallets, currencies and bounties
are `PROTECT`, so financial history cannot be deleted by deleting a related row.

## Local development and tests

Follow the main README setup, then:

```bash
make migrate
make run-server
make run-celery-beat  # and make run-celery, for expiry and stalled-work escalation
```

Publishing needs a `TNB` currency (see the main README) and a TNB wallet with a balance for the creator. In a local
shell:

```python
from thenewboston.currencies.models import Currency
from thenewboston.wallets.models import Wallet
from django.db import transaction
with transaction.atomic():
    wallet, _ = Wallet.objects.get_or_create(owner=user, currency=Currency.objects.get(ticker='TNB'))
    wallet.change_balance(1000)
```

Run the tests, which need the PostgreSQL and Redis services from `make run-dependencies`:

```bash
poetry run pytest thenewboston/marketplace
```

`test_races.py` runs concurrent requests on separate PostgreSQL connections (selection, approval, cancellation against
selection, approval against a dispute, two bounties and the game fund spending the same wallet). `test_integration.py`
is the reference payment and refund scenario through the API.

## Deployment and rollback

- The migration only creates new tables, so it is safe on an existing database and needs no data changes. Deploy the
  backend first; the current frontend is unaffected because nothing existing changed.
- Run the Celery worker and Beat as today; `sweep_marketplace_bounties` is added to the schedule.
- `MARKETPLACE_PUBLISHING_ENABLED` (`THENEWBOSTON_SETTING_MARKETPLACE_PUBLISHING_ENABLED=false`) stops new bounties from
  being published, with 503. Everything else keeps working, so funded bounties can still be completed, cancelled,
  refunded, expired and resolved.
- To roll back, first set that flag to false, then deploy the previous code without reversing the migration. Escrow
  lives in its own tables, not in wallets, so it is not lost, but without the app no request or sweep can settle it.
  Before removing the app for good, let funded bounties finish or have staff resolve them, until
  `reconcile_marketplace_escrow` reports nothing held. Never reverse the migration while any escrow is held.

## Known limitations

- A bounty's terms are fixed once published; to change them the creator cancels (refund) and publishes a new one.
- Search is a case-insensitive substring match, adequate for the expected volume; full-text search can come later.
- Links are validated and shown, never fetched or checked; reviewers must treat them as untrusted.
- Disputes have one reason text and no evidence attachments or messaging.
- The selection window, review period and grace periods are constants in `constants.py`, not settings.
