# Startrail

A free solo route puzzle. Launch at cell 0, collect stars, and reach home at cell
35 in at most 18 orthogonal moves. Asteroids and revisits are forbidden. Every
6×6 board has a route collecting all eight stars. There are no stakes or rewards.

## HTTP API

All endpoints omit the trailing slash and use the normal optional JWT header.

| Endpoint | Access | Behavior |
| --- | --- | --- |
| `GET /api/startrail/board` | Public | Today's shared board, using UTC. |
| `GET /api/startrail/board?date=YYYY-MM-DD` | Public | A daily board from today or the previous 365 days. |
| `GET /api/startrail/board?seed=123` | Public | Reproducible practice board for an unsigned 32-bit seed. |
| `POST /api/startrail/results` | Member | Validate a complete route and retain the member's best daily score. |
| `GET /api/startrail/leaderboard?date=YYYY-MM-DD` | Public | Up to 20 daily leaders, plus the viewer's own best score. Date defaults to today. |

The board response has `id`, `mode` (`daily` or `practice`), `date`, `seed`,
`rules_version`, `size`, `start`, `finish`, `move_budget`, `rocks`, `stars`,
`total_stars`, `next_daily_at`, and `personal_best`. Practice responses use null
for `date`, `next_daily_at`, and `personal_best`. Cell indices are row-major.
Dates and seeds cannot be mixed; repeated and unknown parameters are rejected.

Submit `{date, rules_version: 1, path: number[]}`. The path includes launch and
home. Only today and yesterday can be saved, allowing a round begun before UTC
midnight to finish afterward. Older daily boards remain playable and shareable.
The response is `{result: {stars, moves}, personal_best: {stars, moves}, improved}`.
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
legal; it does not establish that a human found it. The game intentionally has
no monetary payouts. Public reads and authenticated submissions have separate
rate limits. No new background worker, environment variable, or third-party
service is required.

## Deployment and checks

Deploy the backend and apply `startrail.0001_initial` before the frontend calls
these endpoints. The migration adds one independent table and index.

Run `poetry run pytest thenewboston/startrail/tests` with the usual PostgreSQL
test service. Coverage includes 366 daily layouts, repeatability, malformed
queries, UTC rollover, archived boards, route and score tampering, guest access,
best-score monotonicity, leaderboard ties and privacy, and concurrent first
submissions. Client engagement events use the existing consent-aware PostHog
flow; `startrail` is allowed as signup attribution.
