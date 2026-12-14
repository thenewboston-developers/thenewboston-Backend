# Casino

The casino is independent of `game_rewards.GameFund`. Migrations create an **empty** fund and enable games; they never mint or transfer coins. Staff deposit existing TNB through the casino UI/API. With 2,500,000 TNB available and the default 1% exposure limit, maximum wagers are 25 TNB on 1,000x Slots, 25,000 TNB on even-money Roulette, 714 TNB on a single number, 25 TNB on 1,000x Lumen Switchback, 12,500 TNB on Blackjack (covering double down), 24 TNB on Lantern Five (three bets of 8, covering a 1,000:1 royal flush on all three), and 31 TNB on Video Poker (covering an 800x royal flush).

`casino` owns the shared fund, ledger, commitments, bets, API, settlement, and reconciliation. `slots`, `roulette`, `plinko`, `blackjack`, `let_it_ride`, and `video_poker` are separate Django apps that own their game rules, catalog metadata, and gameplay tests. Each app registers an immutable `GameDefinition` from `AppConfig.ready()`; shared services consume `GameRules` through the generic registry. [Blackjack](../blackjack/README.md) adds interactive hands, safe action retries, double-down stakes and timeout settlement without changing historical Slots, Roulette or Lumen Switchback behavior. [Lantern Five](../let_it_ride/README.md) is the second interactive game: three bets on a five-card poker hand, two of which can be banked. [Video Poker](../video_poker/README.md) is the third: a deal, one draw with the cards the player holds, and the same safe retries and timeout settlement.

## Money and locking

All financial operations run in `transaction.atomic()` and acquire the singleton casino fund first, then an existing bet/config/commitment as needed, then the wallet. Wallet mutations use the existing wallet service and publish only after commit. Never acquire the casino fund after locking a wallet.

- `balance = deposits + stakes - payouts - withdrawals` (payouts include returned stakes).
- `reserved = sum(total_stake + house_exposure)` across open bets.
- `available = balance - reserved`; this value is never stored.
- `0 <= reserved <= balance` is a database constraint.
- A bet's net house exposure is at most `available * risk_limit_bps // 10000`, evaluated before its stake enters the fund. Exposure is the ruleset's worst case for the whole wager (`GameRules.exposure`): for a single multiplier that is `(multiplier - 1) * amount`; for a roulette table it is the largest payout over the 37 numbers less the total staked, so bets that cannot win together do not add up and a fully hedged table risks nothing.
- Initial and subsequent stakes must remain protected alongside fixed house exposure. Otherwise stakes would appear withdrawable.
- Every accepted bet has one `(user, request_id)` identity and one payout ledger event. Ledger `event_key` supports distinct additional-stake actions for future games.
- Admin deposit/withdrawal IDs share a unique `(user, request_id)` namespace; changing amount or operation on a retry conflicts.

Instant games settle in the same transaction as acceptance. Animations are presentation only. A lost response is recovered by request ID or by replaying the exact request, including its seed and selection. A new ID means a new wager. Interactive games retain their reservation across actions and redact their public result until settlement; each installed interactive ruleset owns its lifecycle hooks. A member has at most one open bet, so an unfinished hand blocks every other wager with `game_in_progress` (409) until it ends or times out. `pay_out` is the shared transfer that closes a bet: it enforces the reservation and wallet invariants and writes the single payout ledger event.

`verify_casino` performs read-only ledger/reservation reconciliation and invokes every installed ruleset's own mathematical checks. A Celery task repeats reconciliation every minute and recovers unexpectedly open **instant** games from their persisted, verified outcome. A corrupt outcome retains its reservation and emits an error; it is never rerolled or silently refunded. Game closure only blocks new bets.

## API

Routes have no trailing slash and use the existing API authentication:

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/api/casino` | Public fund, rules, dynamic limits; authenticated staff receive `can_manage: true`. |
| POST | `/api/casino/commitments` | Authenticated, single-use pre-bet seed commitment, valid for 10 minutes. |
| POST | `/api/casino/bets` | Submit `request_id`, `commitment_id`, `client_seed`, `game`, `rules_version`, integer `amount`, and optional `selection`. |
| GET | `/api/casino/bets` | Own last 20 receipts. |
| GET | `/api/casino/bets/active` | Own open receipt, or JSON `null`. |
| GET | `/api/casino/bets/{request_id}` | Own request recovery; 404 means no committed bet with this ID. |
| POST | `/api/casino/bets/{request_id}/actions` | Interactive action with UUID `action_id`, `action` and integer `expected_revision`. Video Poker encodes its holds in the action, for example `draw:10110`. |
| POST | `/api/casino/fund/deposits` | Staff-only transfer from own TNB wallet; integer `amount` and UUID `request_id`. |
| POST | `/api/casino/fund/withdrawals` | Staff-only transfer of free funds to own TNB wallet; same input. |

Roulette (rules version 2) takes `selection: {bets: [...]}`: one entry per spot, each `{type, amount}` for red/black/odd/even/low/high, `{type: "dozen"|"column", value: 1..3, amount}`, or `{type: "number", value: 0..36, amount}`. A spot may appear once, every `amount` is a whole number of at least 1, and the amounts must add up to the wager's `amount`. A single spot sent the version 1 way (`{type}` or `{type, value}`) is still accepted and stakes the whole wager on it. Slots, Lumen Switchback, Blackjack, Lantern Five and Video Poker accept no selection (omit it, send `null`, or send `{}`). Lumen Switchback version 2 has a fixed sixteen-turn course and payout table; clients cannot choose a path, exit, or risk profile. Amounts must be JSON integers, not floats, booleans, or strings. Lumen Switchback version 2 requires wagers in multiples of 5 TNB for exact 0.2x returns. Blackjack additionally requires even wagers for exact 3:2 payouts, and a Lantern Five wager is the total of three equal bets, so it must be a multiple of 3. A closed or underfunded game rejects before charging. Casino service errors preserve `{code, detail, max_bet?, min_bet?, fund?}`; request identity conflicts return 409.

Financial rows are read-only in Django admin. Fund enabled/risk settings and game enabled/minimum/rules version are editable under locks, and stale admin forms cannot overwrite money. Only installed rules versions may be selected. Admin funding is not a community donation or an investment scheme; no automatic transfer to GameFund exists.

Every bet receipt includes `wallet_balance` and `wallet_modified_date` from the same wallet snapshot. The timestamp is the wallet's ISO 8601 update revision, matching wallet REST/WebSocket responses, not the bet's settlement time. Clients can apply this pair immediately and reject older wallet updates. Replaying an existing request or reading historical/active bets returns the current wallet snapshot; it does not restore the wallet balance from when that bet was placed.

## Published fairness algorithm: hmac-sha256-v1

1. Before wagering, receive the server commitment hash and UUID. The secret is 32 random bytes encoded as 64 lowercase hexadecimal characters. The commitment hash is SHA-256 of those **64 ASCII characters**.
2. Generate a fresh browser client seed after receiving the commitment. It must be 1–128 printable ASCII characters. Submit it with the wager and rules version.
3. HMAC-SHA256 key: decode the server seed hex into 32 bytes. Message: compact JSON encoding of `["casino-v1", game, rules_version, commitment_id, client_seed, counter]`, with no spaces. Counter begins at zero; UUID is its lowercase hyphenated string.
4. Interpret the first eight digest bytes as an unsigned, big-endian 64-bit integer `n`. For bound `b`, reject `n >= 2^64 - (2^64 % b)` and increment the counter. Otherwise use `n % b`. The bounds are 100,000 for Slots version 3 (10,000 for versions 1/2), 37 for Roulette, and 65,536 for Lumen Switchback version 2 (4,096 for version 1); Lantern Five draws five cards with bounds 52, 51, 50, 49 and 48.
5. The server reveals the seed on the settled receipt. Recompute its hash and outcome. Every commitment is usable for at most one accepted bet and is never reused after reveal.

Slots version 3 intervals, in order, have `(multiplier, weight)` values `(0, 68055), (1, 14000), (2, 12000), (5, 4000), (10, 1500), (25, 300), (50, 100), (100, 30), (250, 10), (1000, 5)`. Multipliers are total return including stake. Weights sum to 100,000 and weighted payouts to 96,000: 96% RTP. The 1,000x prize occurs on 5 of 100,000 draws. Matching reel symbols visualize this weighted outcome; reels are not independently sampled. New symbols are `star` (25x), `crown` (250x) and `gold_seven` (1,000x). Losing draw `d` shows permutation `d % 504` of three distinct symbols from `(cherry, lemon, bell, bar, star, diamond, seven, crown, gold_seven)`, in that order.

Historical Slots versions 1 and 2 stay installed so their receipts still settle and verify. Both retain intervals `(0, 5885), (1, 1600), (2, 2000), (5, 400), (10, 100), (50, 10), (100, 5)` out of 10,000 and their original symbols (`cherry` 1x, `lemon` 2x, `bell` 5x, `bar` 10x, `diamond` 50x, `seven` 100x). They differ only in the symbols of a losing draw `d`:

- Version 1 always shows `cherry, lemon, bar`.
- Version 2 shows line `d % 120` of the 120 ordered lines of three different symbols, in `itertools.permutations(('cherry', 'lemon', 'bell', 'bar', 'diamond', 'seven'), 3)` order: line 0 is `cherry, lemon, bell` and line 119 is `seven, diamond, bar`. A losing spin therefore never shows a matching pair, and its symbols never affect a payout.

Roulette is single-zero, uniform 0–36, with 2x outside bets, 3x dozens/columns and 36x single-number total returns. Zero loses all outside bets. Every offered selection has RTP 36/37. All current payouts are exact whole TNB.

Roulette rules version 1 settles one spot per spin and records `multiplier` in its result. Version 2 settles chips on several spots with one draw: the result records `number`, `color` and `payout`, the sum of `amount * multiplier` over the bets that win on that number. Bets are stored in table order (red, black, odd, even, low, high, dozens, columns, numbers), so the same chips always produce the same receipt. Both versions use the same draw; because the rules version is part of the HMAC message, the same seeds land on different numbers in each version.

Lumen Switchback version 2 makes one uniform draw `d` from 0–65535. Read its sixteen binary digits from most significant to least significant, retaining leading zeroes: 0 means turn counterclockwise and 1 means turn clockwise. The zero-indexed exit is the sum of those digits. Its seventeen total-return multipliers are `[1000, 130, 26, 9, 4, 2, 0.2, 0.2, 0.2, 0.2, 0.2, 2, 4, 9, 26, 130, 1000]`. Payouts use exact integer fifths of the wager, never floating-point money or rounding. Exit `k` has probability `C(16, k) / 65536`, giving RTP `162163 / 163840 = 98.9764404296875%` and house edge `1.0235595703125%`. Either 1,000x exit occurs once per 32,768 runs on average. The animation replays the accepted result and cannot affect settlement.

Historical Lumen Switchback version 1 retains twelve turns and multipliers `[50, 18, 8, 3, 1, 0, 0, 0, 1, 3, 8, 18, 50]`, draw bound 4,096 and RTP `3898 / 4096 = 95.166015625%`. Its one-TNB minimum and historical receipts are unchanged.

The game identifiers `plinko` (Lumen Switchback) and `let_it_ride` (Lantern Five) are part of the HMAC input and must remain stable across name changes. The browser puzzles do not submit wagers or change any receipts.

The Lumen Switchback catalog publishes the active `rows`, `bet_increment` and a `payout_table` of `{slot, multiplier, probability}` entries. Its receipt result is `{draw, path, slot, multiplier}`. Receipts must be verified using their own rules version, independently of the current catalog. The historical v1 vector (server seed 64 zeroes, client seed `test-client`, commitment `00000000-0000-0000-0000-000000000001`) still produces draw 366, exit 6 and multiplier 0.

Migration `0004_plinko` enables a previously unconfigured game without transferring funds or changing existing configuration. Its reverse disables Lumen Switchback and retains financial history and configuration; after reversing and reapplying, an administrator must explicitly re-enable that retained configuration.

Unrevealed seeds are encrypted using a domain-separated key derived from Django `SECRET_KEY`, and excluded from API/admin output. Keep that key stable until outstanding commitments expire and all open bets settle. Settled receipts retain revealed seeds so verification survives later rotation. Verification demonstrates result reproducibility; it does not replace the ledger or funding constraints.

## Jackpot upgrade deployment

Deploy the frontend supporting both generations before the backend. Migration `0006_jackpot_rules` selects Slots v3, Lumen Switchback v2, Lantern Five v2 and Video Poker v2 for new wagers, preserving enabled/minimum settings and all financial records. Every historical rules version remains installed; open card hands and recovered receipts use their stored version. Stale clients requesting a previous version are rejected before charging.

Retain the 1% maximum net exposure policy. Before activation, fund enough available TNB for desired wager limits: at least 1,998,000 TNB supports a 20-TNB wager at 1,000x; maintain an additional buffer because open hands reserve funds. The 0.2x Lumen Switchback return uses multiples of five TNB; it does not add fractional wallet balances. Run `verify_casino` after deployment to reconcile reservations and ledgers and verify every ruleset.

## Adding games

Create a Django game app that implements `casino.contracts.GameRules`, provides a `GameDefinition` catalog descriptor, and registers it in `AppConfig.ready()`. A game whose wager spreads over several outcomes overrides `prepare_selection` (canonical selection for the amount), `exposure` (worst-case net cost) and `payout` (total returned for a result); the defaults describe a single total-return multiplier. Install the app and explicitly configure its shared `CasinoGameConfig` row. The registry exposes installed game IDs to serializers and supplies rules to the catalog, admin validation, settlement, recovery, and deployment verification; shared casino code needs no branches for a new game name. Treasury limit arithmetic stays shared, while game-specific catalog data receives a callback for displaying those limits.

Register all historical immutable `(game, version)` rules, even after selecting a newer version in configuration. Never change a historical game's identity, selection normalization, outcome mapping, or fairness draw sequence. The current rules registry records settlement mode, and instant recovery deliberately excludes future interactive games. An interactive game must implement its own action IDs, revision checks, timeout behavior and settlement handler; it must protect permitted future actions at acceptance and preserve the lock order and ledger invariants. Future additional stakes use unique per-action ledger event keys and increase both fund balance and reservation without increasing precommitted house exposure.
