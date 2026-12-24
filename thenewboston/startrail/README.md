# Startrail

A free solo route puzzle. Launch at cell 0, collect stars, and reach home at cell
35 in at most 18 orthogonal moves. Asteroids and revisits are forbidden. Every
6×6 board has a route collecting all eight stars. Play is free. A member can earn
the existing community fund's configured TNB reward for one perfect daily result
per UTC date, while that fund is enabled and sufficiently funded. Practice has
no payout, and retries never pay again for the same day.

## HTTP API

All endpoints omit the trailing slash and use the normal optional JWT header.

| Endpoint | Access | Behavior |
| --- | --- | --- |
| `GET /api/startrail/board` | Public | Today's shared board, using UTC. |
| `GET /api/startrail/board?date=YYYY-MM-DD` | Public | A daily board from today or the previous 365 days. |
| `GET /api/startrail/board?seed=123` | Public | Reproducible practice board for an unsigned 32-bit seed. |
| `POST /api/startrail/results` | Member | Validate a complete route and retain the member's best daily score. |
| `POST /api/startrail/reward` | Member | Explicitly retry a reward for a saved perfect daily result. |
| `GET /api/startrail/leaderboard?date=YYYY-MM-DD` | Public | Up to 20 daily leaders, plus the viewer's own best score. Date defaults to today. |

The board response has `id`, `mode` (`daily` or `practice`), `date`, `seed`,
`rules_version`, `size`, `start`, `finish`, `move_budget`, `rocks`, `stars`,
`total_stars`, `next_daily_at`, `personal_best`, and `reward`. Practice responses use null
for `date`, `next_daily_at`, and `personal_best`. Cell indices are row-major.
Dates and seeds cannot be mixed; repeated and unknown parameters are rejected.

Submit `{date, rules_version: 1, path: number[]}`. The path includes launch and
home. Only today and yesterday can be saved, allowing a round begun before UTC
midnight to finish afterward. Older daily boards remain playable and shareable.
The response is `{result: {stars, moves}, personal_best: {stars, moves}, improved, reward}`.
Scores, user IDs, and other extra client fields are rejected.

The leaderboard response is
`{date, rules_version, entries: [{rank, user: {id, username}, stars, moves}], personal_best}`.
The ranking is most stars, then fewest moves. Equal scores share the same rank;
completion time is never a tiebreaker. Routes and private account fields are not
published. All responses are private and noncacheable because some include a
personal best.

## Reproducibility and integrity

Version 1 uses an explicitly implemented xorshift32 sequence, bounded route
search, and immutable cached layouts. A known valid fallback prevents rare
search exhaustion from producing an unsolvable board. Stars lie on a valid
18-move solution; asteroids lie outside it. The layout fixture in the rules
tests is part of the version contract. Change `RULES_VERSION` and migrate the
constraints if changing generation or scoring.

The API replays every submitted route and computes its score. It uses a unique
member/date/version constraint and locks the member row before a best-score
upsert, including the first submission. This prevents simultaneous submissions
from downgrading the best score. Repeated and worse routes are harmless.

Boards are public and solvable offline. Validation establishes that a route is
legal; it does not establish that a human found it. Public reads and authenticated
submissions have separate rate limits. No new background worker, environment
variable, or third-party service is required.

## TNB rewards

The board's `reward` is `{amount, currency: "TNB", available, claimed, can_claim}`.
`amount` uses `game_rewards.services.REWARD_AMOUNT` (currently 100).
`available` describes the global fund: enabled, configured with TNB, and able to
cover a full payout. `claimed` means this member already received the day's
payout. `can_claim` means the member has a stored eight-star result for today or
yesterday and has not been paid, independently of current fund availability.
Guests and practice boards cannot claim. Reading a board never moves money.

Saving a perfect daily result attempts payment. The result's `reward` receipt is
`{status, amount, currency: "TNB", already_claimed}`. Status is `paid`,
`fund_empty`, `not_eligible`, or `retry` for a recoverable payout error. An already
paid retry returns the original recorded amount and `already_claimed: true`;
the browser must not describe that as a new credit.

`POST /api/startrail/reward` accepts only `{date: "YYYY-MM-DD"}` and returns
`{reward, personal_best}`. It uses the caller's saved perfect result, so an
unfunded or interrupted payment can be retried without replaying the route.
The same today/yesterday grace applies. Invalid or other-user claims cannot pay.

`StartrailDailyReward` has a unique member/date identity independent of rules
versions. Its ID is the Startrail source ID in the existing `GameRewardDecision`
ledger. A member `NO KEY UPDATE` lock serializes score and claim creation while
allowing another game's first-wallet foreign-key check. Settlement locks the
fund before the wallet, conserves fund balances, and records exactly one paid
decision. A failed payout rolls back its nested savepoint while retaining the
validated score. Only Startrail's unfunded decisions can be retried; existing
computer-game settlement behavior is unchanged.

Paid rewards appear in `/api/game-rewards/leaderboard?game=startrail`, the hub's
top earners and latest payouts, and profile puzzle earnings. Profiles add a
`puzzles` array containing `{game, completed_days, perfect_days, earned,
last_played_at}`. Completion and perfect counts use distinct daily dates across
rules versions. Existing board-game results and challenge flows are unchanged.

## Deployment and checks

Deploy the backend and apply its migrations before the frontend calls these
endpoints. Startrail adds result and daily reward identity tables; the reward
ledger adds `startrail` to its supported game choices.

Run `poetry run pytest thenewboston/startrail/tests` with the usual PostgreSQL
test service. Coverage includes 366 daily layouts, repeatability, malformed
queries, UTC rollover, archived boards, route and score tampering, guest access,
best-score monotonicity, leaderboard ties and privacy, and concurrent first
submissions, payout races, cross-game wallet creation, balance conservation,
fund refill/retry, payout rollback, and reward/profile integration. Client
engagement events use the existing consent-aware PostHog
flow; `startrail` is allowed as signup attribution.
