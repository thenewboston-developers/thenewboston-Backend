# Project setup

**SECTIONS**
1. [Initial Project Setup](#initial-project-setup)
2. [Essential Developer Guidelines](#essential-developer-guidelines)


# Initial Project Setup

1. Install Python version 3.10.13 and make sure it is being used in the following steps and later during development
   (it is recommended to use [pyenv](https://github.com/pyenv/pyenv) for Python versions management)

2. Install Poetry

```bash
export PIP_REQUIRED_VERSION=24.2
pip install pip==${PIP_REQUIRED_VERSION} && \
pip install virtualenvwrapper && \
pip install poetry==2.1.3 && \
poetry config virtualenvs.path ${HOME}/.virtualenvs && \
poetry run pip install pip==${PIP_REQUIRED_VERSION}
```

3. Clone the Repository

```bash
git clone https://github.com/thenewboston-developers/thenewboston-Backend.git
```

4. Copy the settings templates into a new local directory:

```bash
mkdir -p local
cp thenewboston/project/settings/templates/settings.dev.py ./local/settings.dev.py
cp thenewboston/project/settings/templates/settings.unittests.py ./local/settings.unittests.py
```

5. Install / upgrade docker as described at https://docs.docker.com/engine/install/
```bash
# Known working versions described in the comments below

docker --version # Docker version 26.0.1, build d260a54

# (!!!) At least Docker Compose version v2.24.0 is required
docker compose version # Docker Compose version v2.26.1
```

6. Commands for setting up local environment. Run the following commands:

```bash
make run-dependencies  # Sets up the necessary Docker containers for Redis and PostgreSQL
make update            # Installs project dependencies, pre-commit and applies database migrations
```

7. Fire Up the Server 🚀

```bash
make run-server       # Starts the Django development server
```

8. Create a superuser and configure the initial data

```bash
make superuser        # Creates a Django superuser account
```

After creating the superuser, you need to set up some initial data:

1. Go to Django admin at http://localhost:8000/admin/
2. Log in with your superuser credentials
3. Navigate to **Currencies** and manually add a currency with the ticker **TNB**
4. Navigate to **Invitation limits** and manually set an invitation limit for your superuser

Now you're all set! The backend is up and ready for action.


# Essential Developer Guidelines

To contribute effectively, follow these guidelines:

- Branch off (new branch) from `master` for new features or fixes.
- Do your work and run `make lint` to ensure code quality.
- Open a Pull Request (PR) for review.
- Wait for approval before merging to `master`. No direct pushes, please!

# Backgammon

Backgammon supports free computer practice and human challenges, with optional TNB stakes for human matches. Matches are played to 1, 3, or 5 points. Singles, gammons, backgammons, doubling-cube ownership, and the Crawford game determine the point score. The TNB stake is fixed for the entire match: cube decisions never increase the coin commitment. Computer games cannot carry a stake.

The server owns dice rolls, legal turns, match clocks, and settlement. A complete turn must use the maximum number of playable dice, including the larger die when only one can be played. Actions include an `expected_version` so stale requests cannot replay moves or payments. Stake, refund, and payout entries are recorded in the match ledger. Free games do not require a wallet.

The API is under `/api/backgammon/matches`. Creation requires a UUID `request_id` that is reused for retries, and selects `mode`, `opponent_id` for human games, `difficulty`, `stake_amount`, `target_score`, and `time_limit_seconds`. Pending matches are invitations; their actions are `accept`, `decline`, and `cancel`. Active match actions are `roll`, `move`, `double`, `respond-double`, `next-game`, and `resign`. A finished match can create a `rematch`. The detail response includes available complete turns for the player currently moving. Public match state supports spectating; pending invitations are private to their participants.

The computer is a local heuristic opponent, not GNU Backgammon or a tournament-strength engine. Easy chooses legal outcomes randomly, normal evaluates board position, and hard considers sampled replies. Computer turns run through Celery. Run both the worker and Beat scheduler alongside the API; the scheduler also handles abandoned challenges and match clocks. New database tables are installed by the normal deployment migration step.

Run the game tests with `poetry run pytest thenewboston/backgammon/tests`. Tests require the same PostgreSQL and Redis services as the rest of the backend suite.

# Chess

Visitors can play free computer games using a guest session. Members can also challenge one another and optionally stake equal amounts of TNB. White moves first. The challenger chooses White, Black, or a random color. A rematch between members swaps colors. Invitations expire after five minutes.

Create a match with `POST /api/chess/matches`. Send a UUID `request_id` and `mode` (`computer` or `human`). Reuse the UUID on retries. Options include `color` (`white`, `black`, or `random`), `difficulty` (`easy`, `normal`, or `hard`), and `time_limit_seconds` (300, 600, 900, or 1800 per player). Human challenges require `opponent_id` and may include `stake_amount`.

Send actions to `/api/chess/matches/{id}/{action}` with the match's `expected_version`. Invitations support `accept`, `decline`, and `cancel`. Active matches support `move` and `resign`. Finished games support `rematch`. A move uses UCI notation, such as `{"expected_version": 1, "move": "e2e4"}`. For promotion append `q`, `r`, `b`, or `n` to the move. The match detail shows the board from a8 to h1, with uppercase White pieces, lowercase Black pieces and dots for empty squares. It includes `legal_moves` in UCI notation, `history` in standard algebraic notation and `moves`, the same game in UCI notation for replaying earlier positions.

The server validates moves, including castling, en passant, and promotion. It automatically draws on stalemate, insufficient material, threefold repetition, or 50 moves by each side without a pawn move or capture. A player who runs out of time loses unless the opponent lacks mating material, in which case the game is drawn. Each player gets their stake back on a draw. The winner takes both stakes in decisive games.

Run Celery and Beat for computer turns, clock enforcement, and expired invitations. Run `poetry run pytest thenewboston/chess/tests` for the game tests.

# Reversi

Reversi (Othello) supports free computer practice, including guest play without an account, and human challenges with optional TNB stakes. Black moves first. The creator picks `color` (`black`, `white`, or `random`, decided by the server), and the opponent sees the colors before accepting. A rematch between two members swaps colors. Computer games cannot carry a stake.

The server owns the board, legal moves, clocks, and settlement. A move must outflank at least one opposing disk. A player without a legal move passes automatically; the game ends when neither player can move, and the side with more disks wins. Both stakes form the prize: the winner receives the whole pool with no fee, and a draw returns each stake. Resigning or running out of time loses the match. Actions include an `expected_version` so stale requests cannot replay moves or payments. Stake, refund, and payout entries are recorded in the match ledger. Free games do not require a wallet.

The API is under `/api/reversi/matches`. Creation requires a UUID `request_id` that is reused for retries, and selects `mode`, `opponent_id` for human games, `difficulty`, `color`, `stake_amount`, and `time_limit_seconds` (300, 600, 900, or 1800 per player for the whole match). Pending matches are invitations that expire after five minutes; their actions are `accept`, `decline`, and `cancel`. Active match actions are `move` (`row` and `column`, zero-based from the top-left) and `resign`. A finished match can create a `rematch`. The detail response includes `legal_moves` for the side to move and `last_move` with the flipped disks. Reversi has no hidden information, so a member's started match can be watched by anyone. Invitations that are pending or never started are private to their participants, and guest games are private to their guest session (`X-Guest-Token`, see `DEPLOY.md`).

The computer is a local opponent. Easy plays a random legal move, normal picks the best position one move ahead, and hard searches four moves ahead and plays the last eight squares exactly. Computer turns run through Celery, and the search runs before the match row is locked. Run both the worker and Beat scheduler alongside the API; the scheduler also expires challenges, flags fallen clocks, and retries missed computer turns. New database tables are installed by the normal deployment migration step.

Run the game tests with `poetry run pytest thenewboston/reversi/tests`.

# Shoal Survey

Place five shoals on a 10 × 10 reef. The first player to locate all 17 fish wins. Every fifth valid scan counts fish in the surrounding eight squares, including those already found. The optional `nearby` field can be zero. It is absent from ordinary scans and older records.

The API remains at `/api/battleship/matches`. Stable match, reward and notification identifiers preserve invitations, existing boards, worker queues and settlement history.

# Mancala

Mancala is the Kalah game: six pits a side with four stones each. A move sows one pit counter-clockwise, one stone per pit, through the mover's own store and past the opponent's. A last stone in the mover's store earns another turn. A last stone in an empty pit on the mover's side captures it together with the stones opposite, if there are any. When one row is empty the stones left in the other row go to that row's owner, and the fuller store wins. Equal stores are a draw.

The API is under `/api/mancala/matches` and follows the Backgammon and Shoal Survey conventions: creation takes a UUID `request_id` (reuse it when retrying), `mode`, `opponent_id` for human games, `difficulty`, `stake_amount`, and `time_limit_seconds` (300, 600, 900, or 1800). Pending matches are invitations with `accept`, `decline`, and `cancel`. Active matches take `move` with `pit` (0-5, counted in sowing order, so 5 is next to the mover's store) and `resign`; a finished match can create a `rematch`. Every action carries `expected_version`. The side that moves first is chosen at random when the game starts.

`board` is a list of 14 counts in sowing order: indexes 0-5 are the host's pits, 6 the host's store, 7-12 the guest's pits, and 13 the guest's store. The detail response also carries `recent_moves`, the last eight moves with the board after each one, so a client can show every pit the computer played between two polls. Boards are public and started matches can be watched; pending invitations are visible only to their two players.

Human matches can carry equal, fixed TNB stakes. The challenger's stake is locked when the challenge is sent and the opponent's when it is accepted. The winner receives both; a draw refunds both; a cancelled, declined, or expired challenge refunds the challenger. Each player has one clock for the whole match that runs only on their turns. Running out of time or resigning loses the match. Stakes, refunds, and payouts are recorded in the match ledger.

Computer games are free. Signed-out visitors can play them too, with the guest session described in `DEPLOY.md` (`X-Guest-Token`): a guest game is private to its session, cannot carry a stake, and a win only previews the reward an account would have earned. Easy plays any legal pit, normal looks two moves ahead, and hard searches deeper within a fixed budget of positions. Computer turns run through Celery, one pit per task, and the 15-second sweep also settles expired challenges and clocks and retries computer turns that were not delivered. Keep the worker and Beat running.

Run the game tests with `poetry run pytest thenewboston/mancala/tests`.

# Dots and Boxes

Dots and Boxes supports free computer practice, including guest play without an account, and human challenges with optional TNB stakes. The board is 3, 4, or 5 boxes a side (`board_size`). Players take turns drawing one line between two neighbouring dots. Drawing the fourth side of a box claims it and keeps the turn, so one turn can be several lines. The game ends when every box is claimed; the player with more boxes wins, and equal boxes (possible on the 4 by 4 board) is a draw.

The server owns the board, clocks, and settlement. Blue is the player who created the match and draws first; red is the invited member or the computer. Both stakes form the prize: the winner receives the whole pool with no fee, and a draw returns each stake. A cancelled, declined, or expired challenge refunds the challenger. Each player has one clock for the whole match that runs on their turns, including while they keep the turn. Resigning or running out of time loses the match. Stake, refund, and payout entries are recorded in the match ledger. Free games do not require a wallet, and computer games cannot carry a stake.

The API is under `/api/dots-and-boxes/matches`. Creation requires a UUID `request_id` that is reused for retries, and selects `mode`, `opponent_id` for human games, `difficulty`, `board_size`, `stake_amount`, and `time_limit_seconds` (300, 600, 900, or 1800). Pending matches are invitations that expire after five minutes; their actions are `accept`, `decline`, and `cancel`. Active match actions are `move` (one `line` number per request) and `resign`. A finished match can create a `rematch`, which the player who asks for it opens as blue. Every action carries `expected_version`.

Lines are numbered row by row: first the horizontal lines from the top edge down, then the vertical lines, left to right within each row of boxes (`rules.py` has the exact layout). `lines` and `boxes` hold 0 for open, 1 for blue, and 2 for red. `moves` lists the line numbers in the order they were drawn, so a client can replay the lines drawn between two polls. A member's started match can be watched by anyone. Pending invitations are private to their participants, and guest games are private to their guest session (`X-Guest-Token`, see `DEPLOY.md`).

The computer is a local opponent. Easy takes any box on offer and otherwise draws at random. Normal also avoids giving boxes away while it can, then gives away as few as possible. Hard adds chain control (it may leave the last two boxes of a chain to make the opponent open the next one) and solves the position exactly once it is small enough, within a fixed budget. Computer turns run through Celery: the whole turn is planned before the match row is locked and commits at once. Run both the worker and Beat scheduler alongside the API; the scheduler also expires challenges, flags fallen clocks, and retries missed computer turns. New database tables are installed by the normal deployment migration step.

Run the game tests with `poetry run pytest thenewboston/dots_and_boxes/tests`.

# Hex

Hex is played on a rhombus of hexagonal cells, 7, 9, 11 (the default), or 13 to a side. Red moves first and wins by joining the top and bottom edges with an unbroken chain of red stones; Blue wins by joining the left and right edges. Players take turns placing one stone on any empty cell, and stones never move or come off. A game cannot be drawn: a full board always holds exactly one winning chain.

Moving first is a large advantage, so matches between two players use the swap rule: as the reply to Red's first stone, and only then, Blue may take that stone over instead of placing one. The stone turns blue and moves to its mirror cell (row and column exchanged), the players keep their colours and edges, and Red moves next. Computer games have no swap: the player is Red and keeps the opening.

The API is under `/api/hex/matches` and follows the Checkers conventions: creation takes a UUID `request_id` (reuse it when retrying), `mode`, `opponent_id` for human games, `difficulty`, `stake_amount`, `time_limit_seconds` (300, 600, 900, or 1800), and `board_size`. Pending matches are invitations with `accept`, `decline`, and `cancel`. Active matches take `move` with `cell`, `swap`, and `resign`; a finished match can create a `rematch`, in which the player who asks moves first. Every action carries `expected_version`.

`board` lists the cells row by row (`cell = row * board_size + column`) as 0 for empty, 1 for red, and 2 for blue. A cell touches its row neighbours, the cells above it in the same and the next column, and the cells below it in the previous and the same column. The detail response adds `can_swap` for the player who may swap right now, `last_move`, and, once a side has connected, `winning_path`: the shortest chain of that side's stones between its edges. Started matches are public and can be watched; pending invitations are visible only to their two players.

Human matches can carry equal, fixed TNB stakes. The challenger's stake is locked when the challenge is sent and the opponent's when it is accepted. The winner receives both, and a cancelled, declined, or expired challenge refunds the challenger. Each player has one clock for the whole match that runs only on their turns. Running out of time or resigning loses the match. Stakes, refunds, and payouts are recorded in the match ledger.

Computer games are free, and signed-out visitors can play them with the guest session described in `DEPLOY.md`. A signed-in player who completes a connection against the computer earns the 10 TNB community fund reward described below, at any difficulty; timeouts and resignations earn nothing. The computer scores positions by two-distance, the evaluation classic Hex programs use: easy plays a random cell on either side's shortest path, normal picks among the moves that score best, and hard searches three moves deep. Computer turns run through Celery, and the 10-second sweep also settles expired challenges and clocks and retries computer turns that were not delivered. Keep the worker and Beat running.

Run the game tests with `poetry run pytest thenewboston/hex/tests`.

# Direct messages

Two members have one private conversation, which begins with the first message. The API names a conversation by the other member's user id, so it can be opened before anything was written:

- `GET /api/conversations` lists the member's conversations, the one with the latest message first, with `unread_count` for the whole inbox. `GET /api/conversations/unread-count` returns that count alone.
- `GET /api/conversations/<user_id>/messages` returns `{conversation, has_more, results}` with the latest messages, oldest first. `?before=<message id>` reads further back and `?limit=` (40 by default, 100 at most) sets the page.
- `POST /api/conversations/<user_id>/messages` sends `{content, client_id}`. `content` holds up to 4,000 characters of plain text. `client_id` is an optional UUID that the client makes up: sending it again returns the stored message instead of a second one, which makes a retry after a network failure safe.
- `PATCH` and `DELETE /api/conversations/<user_id>/messages/<message_id>` edit and delete a message. Only its sender can, and a deleted message is gone for both members.
- `POST /api/conversations/<user_id>/read` records that the member has read the conversation, up to `message_id` when one is given. The other member sees how far, as `user_last_read_message_id`.
- `POST` and `DELETE /api/conversations/<user_id>/block` block the messages of a member and let them through again. While either of the two blocks the other, neither can send or edit. Nothing is deleted and both can still read.

A member can send 60 messages a minute and begin 20 new conversations a day; answering someone does not count. Messages do not create notifications: the inbox keeps its own unread count.

Each member has a private stream at `ws/direct-messages/<user_id>`, authenticated like the notification stream. It carries `create.direct_message`, `update.direct_message`, `delete.direct_message` and `update.conversation` (read receipts and blocks). Every event holds the conversation the way its receiver sees it and their `total_unread_count`. A client reports that its member is typing by sending `{"type": "typing", "user": <user id>}` on the same stream; the other member receives `update.direct_message_typing`, at most once every two seconds, and only when the two already have a conversation that is not blocked.

Run `poetry run pytest thenewboston/direct_messages/tests` for the API, the stream and the limits.

# Home channel

The home page is a public channel of posts. `ws/feed` streams what happens to them to anyone, signed in or not, so its messages never hold what only one viewer may know.

- `POST /api/posts/<id>/react` and `POST /api/posts/<id>/unreact` take `{emoji}` and add or remove one emoji of the member. Both return `{reactions}` and change nothing when the emoji is there already, or is not there. A member can react to a post with several emojis, and a post holds 20 different emojis at most.
- Every post comes with `reactions`: one `{emoji, count, user_ids, usernames}` per emoji, in the order the emojis were first used. `user_ids` holds everyone and tells a viewer which emojis are their own; `usernames` names the first 12.
- A change goes out as `update.post_reactions` with `post_id` and `reactions`. The author of a post gets one `POST_REACTION` notification per member who reacts, for the first emoji only.
- A member who writes a post reports it with `{"type": "typing", "channel": "general"}` on their own `ws/direct-messages/<user_id>` stream. The home channel receives `update.feed_typing` with `user: {id, username}`, at most once every two seconds per connection.

Run `poetry run pytest thenewboston/social/tests` for the posts, their reactions and the stream.

# Computer games and the community game fund

Connect Five now supports private computer matches at easy, normal, and hard difficulty. Create one with `POST /api/connect-five/matches/computer`, a UUID `request_id`, `difficulty`, and `time_limit_seconds` (300, 600, 900, or 1800). Reuse the request ID after a network failure. Both sides start with two of each special; computer matches have no stakes, paid purchases, or ranked statistics. Moves and resignations require `expected_version`. The detail response includes `active_side`, `winner_side`, `version`, and `server_time`; the frontend polls private computer matches. Celery runs computer turns and the existing timeout sweep retries missed work. Keep both the worker and Beat running.

The shared fund pays members **100 TNB per completed computer win** at any difficulty. Each game requires a winning finish.

- **Chess** requires checkmate.
- **Checkers** requires leaving the opponent without a legal move.
- **Connect Five** requires five connected pieces.
- **Shoal Survey** requires locating every fish.
- **Backgammon** requires winning the whole match, including when the computer declines a double.
- **Reversi** requires finishing with more disks.
- **Mancala** requires finishing with the fuller store.
- **Dots and Boxes** requires claiming more boxes on a completed board.
- **Hex** requires joining both of the player's edges.

Timeouts, resignations, draws, partial Backgammon rounds, and human matches do not earn fund rewards. Human stakes continue to use their existing settlement paths.

`GET /api/game-fund` publicly reports the balance, reward amount, funded wins, deposited/paid totals, and availability. Authenticated players contribute from their TNB wallet with `POST /api/game-fund/deposits` and `{amount, request_id}`. Amounts must be whole TNB from 1 through 1,000,000,000. Contributions are final and cannot be withdrawn. Reusing a donor's request ID with the same amount returns the original receipt; changing the amount returns 409.

The pool starts empty. Finished Tribes tournaments also fund it with their collected land payments, opening-market sales, historical immigration fees and construction speed-ups. These transfers have tournament source receipts. Historical settled revenue is transferred once during the explicit Tribes cutover.

The fund must be enabled and hold at least the reward amount when the win completes. Starting a match does not reserve a reward. Later contributions never pay earlier unfunded wins. Completed computer matches record `computer_reward` as `paid`, `fund_empty`, `not_eligible`, or `guest`. A guest receipt shows what a member could have earned and does not transfer TNB. Active and historical matches can have a null receipt. No client-facing reward-claim endpoint exists.

Fund decisions, game completion, and wallet changes share a database transaction. Row locks serialize fund spending, unique ledger constraints prevent duplicate deposits or rewards, and database constraints enforce `total_deposited = balance + total_paid`. Django admin exposes read-only ledgers and an `enabled` pause control. Run the normal migrations before starting updated workers; no initial funding or extra infrastructure is required.

Run `poetry run pytest thenewboston/connect_five/tests thenewboston/game_rewards/tests thenewboston/wallets/tests` for computer gameplay, reward integration, and concurrent wallet/fund checks.

# Cometline

Cometline is a one-button arcade game. Everybody flies the same sky each day (UTC), grown from a random seed that is made when the day is first opened. The browser sends the ticks between the player's taps, never a score: `thenewboston/cometline/flight.py` replays them and works out the score, the stars and the coins. The browser plays by its own copy of the rules (`src/pages/Cometline/engine` in the frontend), so a change to one side has to be made in the other. `thenewboston/cometline/tests/flights.json` is shared by both test suites to hold them to that.

- `GET /api/cometline/today` returns the sky, its leaderboard, the comets, and the visitor's own day. The taps on it let the browser fly other players' ghosts.
- `POST /api/cometline/flights` with `{sky, taps, request_id}` records a finished flight. `sky` is the date of the sky, which closes ten minutes after midnight. Reuse the request ID after a network failure.
- `GET /api/cometline/records` lists the best flight of each member in any sky.
- `POST /api/cometline/comets` with `{comet, price}` buys a comet, and `PUT` with `{comet}` flies one the member owns. Comets change only how a flight looks.

Each coin picked up pays 1 TNB from the community game fund, up to 100 a day for each member. The TNB spent on comets goes into the same fund. A flight with coins the fund could not pay keeps its score and is never paid later.

Run `poetry run pytest thenewboston/cometline/tests` for it.

# Games page

`GET /api/games/hub` gives the Games page what the catalogue itself cannot: `plays` (finished and running games per game, in total and over the last seven days), `top_earners` (the five members the reward fund has paid the most), `latest_wins` (its six latest payouts), `your_matches` (the visitor's own board games that are pending or being played, the ones waiting for them first) and `open_casino_game`. It needs no account. A signed-in member gets their own matches, a guest the ones of their guest session (`X-Guest-Token`), and everyone else empty lists. The public numbers are cached for three minutes; the personal part is read on every request and the response is never stored by a shared cache.

Run `poetry run pytest thenewboston/game_hub/tests` for it.

# Tribes

Tribes runs country tournaments under [`/api/tribes`](thenewboston/tribes/API.md). Citizens elect leaders, research recipes, gather resources, build towns and trade. Leaders can launch attacks throughout the tournament. At the deadline, the server freezes the running standings, refunds open orders and jobs, and divides the remaining treasury among citizens. System revenue moves to the community game fund once per tournament.

Keep the Celery worker and Beat running. The existing `tasks.sweep_tribes` job advances tournaments every 30 seconds. Run `python -m thenewboston.manage verify_tribes` to check the scheduler, tournament state and financial receipts.

The [country tournament cutover](thenewboston/tribes/CUTOVER.md) applies to installations transitioning from the pre-country engine. Do not repeat its reset on an existing country tournament installation. Older country tournaments retain their map layout, unlocked recipes and final standings.

For local tests, follow the [disposable PostgreSQL setup](thenewboston/tribes/CUTOVER.md#local-validation-without-production-access) and run `scripts/tribes-local -m pytest thenewboston/tribes/tests thenewboston/game_rewards/tests`. The separate `scripts/tribes-local scripts/rehearse_tribes_transition.py` rehearsal uses synthetic data.

## Hearthfront

The card battler at `/hearthfront` is part of the Games catalog. See the [Hearthfront integration guide](docs/hearthfront.md) for gameplay scope, shared-site authentication, game coins, and deployment.
