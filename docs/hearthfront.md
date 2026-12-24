# Hearthfront

Hearthfront brings the uploaded Battle Core card game into thenewboston. It uses this repository's Django application, PostgreSQL database, authentication, Celery worker, and Celery beat. Its React interface lives in thenewboston-Frontend at `/hearthfront` and is discoverable on `/games`.

## What the migration preserves

- All 136 card definitions: four editions of 32 cards and eight craft-only items, including their existing definition IDs and artwork.
- Four-lane simultaneous battles, hidden plans, heuristic AI, timed rounds, deterministic replays, concessions, and public completed-battle reviews.
- The 24-card starter deck, two-copy deck limit, protected starters, permanent characters, ten character levels, survival XP, consumable items, and automatic deck repair.
- Old Boston, Oddwick, Starfall, and Neon Nexus editions; three five-stage campaigns; permanent crests; and each chapter's distinct boss ability.
- Packs, card marketplace, game coin transfers, player search, public profiles, leaderboard, fort names, custom imagery, and staff balance analysis.
- Alliances, invitations and join requests, shared banks, personal and alliance crafting, readiness transitions, wars, offline defense, elimination, loot settlement, and cooldowns.
- Original responsive artwork and the supplied elemental attack recordings, served by the frontend deployment.

The legacy Core server, account protocol, signed block endpoints, signing-key custody, standalone login, Render configuration, and duplicate analytics initialization are replaced by the host application's infrastructure. No new external service, custody key, or game password is required.

## Identity and initialization

The API lives at `/api/hearthfront/`. It accepts the site's existing JWT bearer token. Django staff sessions are also supported and retain CSRF enforcement for mutations.

On a member's first authenticated game request, `services.ensure_player(user)` provisions one player, a zero-balance game wallet, the founding crest, and 24 protected starter characters. The existing user row is locked during initialization so concurrent first requests cannot create duplicate cards or wallets. Existing thenewboston users keep their original site identity and credentials.

Public catalog, leaderboard, player profiles, finished battle reviews, and versioned game images remain accessible to visitors. Private API responses are not shared-cacheable. Live hidden cards, draw order, and pending opponent plans are never exposed by the Games hub or public review API.

The source ZIP contains code and media, not a live player database. This migration initializes game progress for existing site identities. Importing progress from a separately deployed legacy game requires a separately supplied database export and an explicit user mapping; no username-based automatic import or credential copying takes place.

## Game coins

Hearthfront coins are a dedicated game economy stored in `hearthfront.Account`. They are independent of TNB, registered currencies, the exchange, and the board-game reward fund. An opaque public wallet ID identifies each game account; it has no private key and is not a Core deposit address.

Default rules preserve the source economy:

| Action | Game coin effect |
| --- | --- |
| First game visit | Zero coins; a playable starter deck |
| Campaign or normal skirmish victory | 10 coins |
| Loss, draw, concession, or alliance war | No victory coins |
| Five-card pack | Costs 100 coins |
| Marketplace sale | Seller receives price less a rounded-up 5% fee |
| Player transfer | Transfers existing coins; a one-coin fee by default |
| Bank deposit or withdrawal | Moves existing game coins between personal and alliance balances |
| Staff grant | Creates a wallet audit event with the actor and reason |

Packs, crafting supplies, and fees consume game coins. Player transfers, marketplace sales, shared-bank changes, and settlement use database transactions and deterministic locking. Transfer retries preserve the original transfer using a request UUID and reject reuse with different parameters. Game accounts are capped at JavaScript's maximum safe integer.

Economy and timers are configured in `thenewboston/project/settings/hearthfront.py`. The original `BATTLE_*` tuning names remain for the preserved rules; the transfer fee uses `HEARTHFRONT_TRANSFER_FEE`. They follow the repository's existing local-settings and `THENEWBOSTON_SETTING_` environment overrides.

## Background processing

The existing Celery application registers `tasks.sweep_hearthfront`. Beat schedules it every two seconds, with an expiry that prevents stale queued sweeps from accumulating. Each sweep:

1. Advances up to 200 expired normal matches in deadline order.
2. Advances alliance wars, offline defense, and settlement.
3. Advances personal crafting, alliance crafting, readiness, and peace transitions.

The domain's row locks and transaction boundaries make duplicate processing safe. Failures in one match or timer family are reported through the host Sentry integration and do not suppress the other timer families. No game browser tab or separate infinite-loop worker is required.

## API entry points

| API family | Purpose |
| --- | --- |
| `/api/hearthfront/me` | Initialize/read the current player's game account; update fort name |
| `/api/hearthfront/catalog`, `/editions`, `/campaign` | Card definitions, edition access, campaign progress |
| `/api/hearthfront/collection`, `/deck`, `/packs`, `/listings` | Collection, deck construction, packs, marketplace |
| `/api/hearthfront/matches` | Create, resume, plan, save drafts, or concede normal battles |
| `/api/hearthfront/profiles/USERNAME`, `/leaderboard`, `/battles/UUID` | Public player records and finished battle reviews |
| `/api/hearthfront/wallet`, `/wallet/transfer` | Game coin activity and transfers |
| `/api/hearthfront/alliances`, `/crafting`, `/alliance-wars` | Alliance and workshop gameplay; see the app URL modules for individual actions |
| `/api/hearthfront/internal/` | Staff-only completed-battle and card-balance analysis |

Image responses use the API origin, so the independently deployed frontend can display uploaded avatars, forts, and alliance emblems. Uploaded image bytes remain bounded, normalized, and stored in the application database; normal database backups include them.

The Games hub adds play counts and the current member's unfinished normal battle, without provisioning game accounts when someone merely browses `/games`.

## Deployment and verification

Deploy the backend before the frontend so the new interface never depends on missing endpoints. The initial migration adds new Hearthfront tables without rewriting existing site accounts or game data. The ordinary backend deployment runs migrations and restarts its existing worker and beat services.

The backend workflow now runs a read-only smoke check:

```sh
poetry run python -m thenewboston.manage verify_hearthfront
```

It verifies the new schema, card catalog, starter composition, campaign bosses, supported coin bounds, and Celery task registration/scheduling without creating players or changing balances.

Run the migration and regression checks against PostgreSQL:

```sh
poetry run python -m thenewboston.manage check
poetry run python -m thenewboston.manage makemigrations --check --dry-run
poetry run pytest thenewboston/hearthfront/tests thenewboston/game_hub/tests
python -m unittest discover -s .github/scripts -p 'test_*.py'
```

The port retains the source engine, campaign, marketplace, card retention, hidden-information, image, alliance, crafting, and war tests. Additional integration coverage verifies shared-site authentication, provisioning, internal transfers, worker registration, game discovery, and concurrent ledger operations. SQLite does not establish the row-locking guarantees and is not a substitute for these PostgreSQL checks.

After deployment, check `/api/hearthfront/catalog`, `/hearthfront`, and its namespaced artwork, then verify a signed-in member can enter practice, start/resume a battle, browse the marketplace, and reach the workshop/alliance pages. The separate frontend CI/CD deploys its static assets to the existing S3/CloudFront hosting.

For rollback, revert application changes through the normal CI/CD process while retaining Hearthfront tables. Do not reverse the initial migration after players have created progress; that would remove their game data.

## Provenance

The implementation and original media were migrated from the user-provided `Battle-Core-master.zip`. The source MIT notice is retained in `docs/licenses/hearthfront-MIT.txt`. Character identifiers, rarity, starter protection, element colors, and the source's art direction remain unchanged by the rename.
