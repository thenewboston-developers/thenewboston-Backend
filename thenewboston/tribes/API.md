# Tribes country tournaments

Issue [#504](https://github.com/thenewboston-developers/thenewboston-Backend/issues/504) replaces the previous game within the existing `/api/tribes` routes. The backend is authoritative. Clients send no balances, rates, yields, votes on behalf of another player, or battle scores.

The replacement is local development only until the explicit [cutover procedure](CUTOVER.md). Existing production tournaments finish with their deployed engine through Sunday, December 6. Do not deploy this code over their active state. Historical gameplay is retired; no gameplay conversion exists.

## Setup and geography

Administrators create a tournament with title, cover, starts_at, ends_at (default seven days), max_players and balance_settings. They add reusable country templates and enroll/assign users to their real country before kickoff. Starting assignments are free and housed. Administrators cannot appoint leaders. Once anyone has voted, starts_at, ends_at, election_count and election_seconds are locked; other settings stay editable until kickoff. A country with no players at kickoff is left out of the tournament. The country templates currently cover US, IN, PH, DE, NG, CN, GB, BR, CA and VE.

`countries.py` contains each country's coarse geographic polygon, starting size, terrain shares, richness and deposit capacities. The connected 72×36 world uses five-degree plots and schematic coastlines, not surveyed political boundaries. Nonparticipating countries remain unclaimed land. Island countries include intervening sea and nearby unclaimed islands; fish-fed countries start with coastal fishing grounds. Combat uses Chebyshev distance in **plots**, across both land and sea. Land cannot be captured.

A plot contains 16×16 tiles generated from its private immutable tournament seed and template. `PlotState` stores only mutable deposit balances and placed/reserved buildings; tile arrays never enter the tournament JSON. Terrain is public; richness, seed and undeveloped deposit quantities are not. A construction reservation does not disclose yield. Completed mines expose output and approximate remaining lifetime.

Suggested values remain subject to local playtesting. The stronger defense chosen for the bombard is a 400-point fortress. Weapon ranges are 1–3 plots; footprints are 2×2 or 3×3 tiles. The catalog's `defense_sizes` gives each defense's footprint: a barricade and a stone wall each cover a single tile, so ones of a kind on neighbouring tiles form one line, while a fortress covers 2×2. Country area, travel time and trade balance need larger human playtests before launch.

## Read endpoints

- `GET /catalog`: rules without selecting or creating a tournament.
- `GET /tournaments?before=<id>`: up to 100 non-retired tournament summaries.
- `GET /state?tournament_id=<id>`: current public world plus the viewer's private country/pack data. Each plot of the viewer's own country also carries `resources`, the number of its tiles holding each resource (`{timber: 48, wheat: 32, ...}`, 256 tiles in all), so a citizen can choose where to gather. It repeats what the plot's tiles already show and says nothing about richness or deposits.
- `GET /plots/<plot_id>?tournament_id=<id>`: `{plot,tile_size,tiles:[{x,y,terrain}],buildings:[...]}`. No richness or vein totals are returned for unexplored tiles.
- `GET /activity?tournament_id=<id>&before=<id>`: private country activity, `{results,next_before}`. Each entry is `{id,tribe_id,user_id,username,avatar,text,topic,created_at}`. An entry a player caused has their `user_id`, and its `text` is what they did, starting with a verb in lower case, to be shown after their name (`queued a barricade on Land (17, 11).`). An entry nobody caused has a null `user_id` and a `text` that is a sentence of its own. `topic` is `work`, `stores`, `market`, `land` or `tribe` (the country itself), so the record can be narrowed without reading its words. Texts name plots as the map does (`Land (17, 11)`, counted from 1) and countries by name, never by ID.
- `GET /messages?tournament_id=<id>&tribe_id=<country_id>&before=<id>`: private conversation pagination.
- `POST /message-images`: signed in, multipart `{tournament_id,image}`. Stores one picture for a message the player is about to send and answers `{id,image,width,height}`. JPEG, PNG and WebP up to 10 MB are accepted and kept as a JPEG of at most 1600 pixels a side. The ID is then listed in `image_ids` of the `message` action. A picture that is not sent within a day is removed.
- `GET /invite-candidates?tournament_id=<id>&q=<text>`: elected leaders only. Up to 8 active players whose username matches what was typed (names that start with it first), as `[{id,username,avatar,eligible,reason}]`. `reason` says why a player cannot be invited to the leader's country now (already a citizen, already in the tournament, or an open invitation or application) and is null when they can.
- `POST /transfers/check`: signed in, `{tournament_id}` plus the `transfer_items` fields. Answers `{ok,full,detail}`: whether that transfer would go through now, `full` when only the receiving pack, warehouse or silo lacks room, and the reason it would fail. Nothing moves and no receipt is written. It answers for one amount and never says how much room is left, so other countries' storage stays private.
- `POST /removals/check`: signed in, `{tournament_id,user_id}`. Answers what a `remove_member` action would change now: `{ok,detail,member,work,returned,returned_tnb,lost}`. `work` lists the member's unfinished work in the order it runs. Each row is the job as `GET /state` lists it, plus its own `returned`, `returned_tnb` and `lost`, and an `outcome`: `site_cleared` (the building or defense under construction leaves the map), `upgrade_stopped` (the building stays at `level`), `claim_dropped` (the plot stays unclaimed) or `stopped`. `returned` totals the materials that go back to country storage by item, `returned_tnb` the claim TNB that goes back to the treasury, and `lost` the materials from the member's own pack that are destroyed. When the removal would be refused, the answer is `{ok:false,detail}` with the reason, so only the leader who can remove that member sees the rest. Nothing changes and no receipt is written.

The established JSON names `tribes` and `tribe_id` now refer to countries. Each country has `country_code`, `leader_id`, `members`, `shelter`, `hungry`, `food`, `elections`, `storage`, and private `inventory`/`treasury`. No captain/founder privilege or eight-member cap exists. An election is `{id,opens_at,closes_at,closed,winner_id,my_vote}`. Once closed it also includes `votes`, `outcome` (`most_votes`, `tie`, `no_votes` or `vacant`), `tied` (the members who shared the highest count; the winner was drawn from them) and `usernames` (members' names at closing, keyed by ID). Applications are visible only to their applicant, inviter and destination leader; the old country does not see an application.

Each message carries `images` (`[{id,image,width,height}]`) and `pinned` (`{at,user_id,username}` or null). The state's `messages` holds the latest 200 of the viewer's conversations; `pinned_messages` holds every pinned message of those conversations, however old. A pin belongs to the conversation, so both countries of a letter see it and either may take it off. The catalog's `message_images` and `pinned_messages` give the most pictures a message can show and the most messages a conversation can keep pinned.

The `units` array includes finished weapons waiting in the country's armory as well as deployed weapons and defenses. An armory weapon has `plot_id`, `x` and `y` set to null, no target and an empty `valid_target_ids` list. It cannot attack until the elected leader deploys it. Plot-detail `buildings` contains all actual footprints, including deployed military units.

A player's pack has a 100-item cap, shown in `viewer.storage`. Country `storage.materials` and `.food` separately report `used` and `capacity`; baseline capacities are 1,000 materials and at least 500 food. Each warehouse/silo adds 500 per finished level. A storage building cannot be demolished while its removal would leave existing goods, listings or reservations above the remaining capacity. TNB never consumes storage. Listings and unused job reservations count against their original storage. `viewer.reserved` and the viewer's own country's `reserved` list those unused reservations by item (`null` for other countries). Each member of the viewer's own country carries `pack_room`, the free spaces left in their pack. Existing personal listings can sell after their owner loses country membership.

State reads and actions reconcile elapsed production under the tournament lock. The maintenance gate disables both reads that advance gameplay and all mutations. Retired gameplay returns 404; permanent financial records remain accessible to administrators.

## Actions and receipts

`POST /actions` requires authentication and `{tournament_id,request_id,action,...fields}`. `request_id` is a UUID reused unchanged after an uncertain network result. A committed retry returns current state without repeating payment or mutation; changing its payload returns 409. Failed actions create no success receipt. Country and wallet changes commit atomically with activity and receipts. A terminal rejected action still reconciles any due tournament settlement first.

All IDs are integers. Accounts are `personal` (pack/wallet) or `tribe` (country storage/treasury).

| Action | Fields |
| --- | --- |
| `treasury_deposit`, `treasury_withdraw` | `amount` |
| `transfer_items` | `item`, `quantity`, `source`, `destination`, optional `recipient_tribe_id`, `recipient_user_id` |
| `queue_job` | `kind` gather/craft/build/upgrade, `source`; plot/destination and additional fields depend on the work below |
| `move_job` | `job_id`, `before_job_id` (null moves to end); only own unstarted work |
| `cancel_job` | `job_id`, only the player doing that work; their unstarted work behind it moves up |
| `purchase_land` | `plot_id`, adjacent unclaimed land or sea; country costs and time come from catalog |
| `collect_building` | `plot_id`, `building_id`; collects into country warehouse/silo |
| `demolish_building` | `plot_id`, `building_id`, leader only; no refund; finished houses cannot be demolished |
| `speed_up` | `job_id`, `account`, optional `max_price`; building construction/upgrades only. Costs ceil(seconds until the job's `end_at`/60) TNB, at least 1, so work still waiting in the queue also pays for its wait. Rejected without payment when the price is above `max_price`, the price the payer was shown. The builder's unstarted work behind it moves up |
| `deploy` | `unit_id`, `plot_id`, `tile_x`, `tile_y`, optional `target_id`; leader only |
| `create_listing` | `kind` sell/buy, `item`, `quantity`, `price`, `account`; weapons require `unit_id` and country account |
| `cancel_listing` | `listing_id` |
| `fill_listing` | `listing_id`, `quantity`, `account`; military purchases also need `plot_id`, `tile_x`, `tile_y` |
| `fill_listings` | `account`, `orders:[{listing_id,quantity,...placement}]`; one transaction for the entire basket |
| `vote` | `candidate_id`, a current member; allowed before kickoff during initial voting |
| `apply_join` | destination `tribe_id`, `payer` personal/tribe, optional `max_fee`. Refused when `payer` is personal and the applicant's wallet holds less than the fee |
| `invite` | `user_id`, `payer` personal/inviter/tribe, optional `max_fee`; elected leader invites a player outside the tournament |
| `approve_join`, `reject_join` | `application_id`, destination leader only; approving takes an optional `max_fee`, and an optional `payer` of `tribe` to pay the fee from the treasury instead of the applicant's wallet |
| `accept_invite`, `decline_invite` | `application_id`, invited player only; accepting takes an optional `max_fee` |
| `withdraw_invite` | `application_id`; the inviter or the destination's elected leader takes back an unanswered invitation |
| `confirm_fee` | `application_id`, `max_fee`; whoever pays the fee agrees to a higher one |
| `cancel_application` | `application_id`, applicant only |
| `remove_member` | `user_id`, leader only, never while voting is open |
| `message` | `text`, optional `to_tribe_id` (defaults to own country), optional `image_ids` (the player's own unsent uploads, in the order shown; `text` may be empty when there is one) |
| `edit_message`, `delete_message` | `message_id`, and `text` for editing (may be empty when the message has pictures); author only. Pictures cannot be changed; deleting removes them |
| `react_message` | `message_id`, `emoji` from catalog |
| `pin_message`, `unpin_message` | `message_id`; any member of either country of the conversation |

Gathering specifies owned `plot_id`, `item`, `destination` and `hours` (1–24) or base `quantity`; optional `tile_x`,`tile_y` select a visible resource vein. Without coordinates the first matching visible vein is used; job duration is quantity×360 seconds. Craft/build specifies `item` and `quantity`; buildings and defenses are placed one at a time and require `tile_x`,`tile_y`. Weapon crafting uses `{kind:"craft",item,quantity:1,source}` and produces one unplaced weapon at a time; it requires neither `plot_id`, tile coordinates nor a destination. Any member can manufacture weapons; only the elected leader chooses their first placement and subsequent movement. Workshop requirements apply to a completed workshop anywhere in the country. Upgrade specifies `building_id`. Queues may extend at most 24 hours and never beyond tournament end. Buildings and defenses reserve their footprints immediately. Finished weapons enter country stock without a footprint or target; only the leader deploys them to free tiles. Buildings cannot move; deployed weapons can be repositioned by the leader.

Gathering shows `expected_amount`, not a guaranteed yield. Only tools actually in the gatherer's pack at each elapsed stretch grant a bonus: axes for timber, pickaxes for ore/coal/stone. Listed or warehouse tools do not count. There is no gatherer cap. Queued materials are reserved immediately; unused reservations retain their storage space. Finished output is never refused for lack of room. What a full warehouse or silo cannot take goes into the worker's own pack; only output that fits in neither is lost. A job sent to the pack has no second store, so what a full pack cannot take is lost. Each job counts both in `output_to_pack` and `output_lost` (absent until there is something to count), and records them in activity once, when it completes or is cancelled. At queue time `storage_warning` says the chosen store is likely to be full for some of the output, and `storage_loss` that some of it is likely to be lost because the pack is likely to be full too. Building collection takes only what fits and leaves the rest in the building.

## Economy and membership rules

Production buildings run independently, stop when their local store is full, and have five levels. Output and local capacity increase with level. Mineral veins share finite remaining stock across all extractors; upgrades dig faster without creating ore. Renewable deposits regrow at fixed rates. Simultaneous gathering and buildings share scarce supply in proportion to their current rates. Depletion, building fullness and individual crafting completions are reconciled at their actual times, so extra state polling does not change yields. Poorly placed mines draw from bounded low-yield trace deposits. Houses cost 20 timber/20 stone, take an hour, add four permanent beds, and cannot cover mineral tiles or sea.

Members eat three bread/smoked fish a day, accrued hourly. Starting food covers three days. Bread uses four wheat/three minutes; smoked fish four fish/three minutes. Hunger halves nonfood hand and building harvesting; wheat and fish remain at full rate. Food crafting needs no facility. Completing food or moving it into or out of the silo updates hunger immediately; a batch of bread can restore harvesting before the entire crafting job finishes.

Membership costs 20 TNB×destination population at approval/acceptance. The chosen applicant, consenting inviter, or destination treasury pays. The fee can rise while a request waits, so each pending application carries `max_fee`: the fee when it was sent (or the lower `max_fee` its sender gave), which is the most that is charged. `max_fee` is always the fee on the sender's screen, and a request that names less than the current fee is refused so the page can show the new one. Whoever answers for the paying account (the applicant or invited player for `personal`, the inviter for `inviter`, the destination leader for `tribe`) is the only one who can agree to more: with `confirm_fee`, or by sending `max_fee` with the approval or acceptance when they are the one answering. Any other approval or acceptance, including theirs when it carries no `max_fee`, fails once the fee is above the stored `max_fee`. A fee that fell is simply charged. An application that names the applicant's own wallet is refused while that wallet holds less than the fee, so the applicant hears it and not the leader. The wallet can still run short before approval: each pending application a leader sees for their own country that the applicant pays carries `can_pay` (the balance itself is never sent), and the leader may approve with `payer: tribe` to pay from the treasury instead. The change only goes that way. Pending requests also carry `created_at`. Shelter and funds are checked before any old-country work changes. On a move/removal, production first catches up; all remaining work in the old country is cancelled. Unused country reservations and claim TNB return to the old country. Unused personal reservations are lost. Completed output, weapons, buildings and building stores stay. Wallet, pack and personal listings stay with the player; country listings stay with the old country. A leader cannot leave until a successor is elected.

Votes can change while open. A member who leaves the country withdraws their ballot from elections that have not closed. Only voters and candidates still in the country at closing count. Ties select randomly among the tied members; no votes selects randomly among all current members. The initial election closes at kickoff; `election_count` includes it, and later elections are distributed through the tournament. `election_seconds` controls the voting window. All ballots become public after closing.

Only the owner cancels a personal listing. Any current member can create/cancel country material listings. Weapons/defenses are country listings managed by the current leader. Goods stay committed until cancellation or sale; buy orders reserve TNB only. All fills and intercountry transfers validate destination capacity. No per-resource buying allowance throttles trade.

## Notifications

Players are told what happens while they are away through the site's notifications (`/api/notifications`, pushed over `ws/notifications/<user id>`). `notices.py` compares a tournament before and after every action and every sweep, so the same event is announced once however it came about. Every payload carries `notification_type`, `tournament_id`, `tournament_title` and `tribe` (`id`, `name`, `country_code`: the recipient's country, or the country the request is about).

| `notification_type` | Sent to | Also carries |
| --- | --- | --- |
| `TRIBES_APPLICATION_RECEIVED` | the leader of the country applied to | `application_id`, `applicant`, `status` |
| `TRIBES_APPLICATION_ANSWERED` | the applicant, when the leader approves or rejects | `application_id`, `leader`, `status` (`accepted`, `rejected`) |
| `TRIBES_INVITATION_RECEIVED` | the invited player | `application_id`, `inviter`, `payer`, `status` |
| `TRIBES_INVITATION_ANSWERED` | the inviter, when the player accepts or declines | `application_id`, `invitee`, `status` (`accepted`, `declined`) |
| `TRIBES_MEMBER_REMOVED` | the removed citizen | `leader` |
| `TRIBES_QUEUE_EMPTY` | a player whose last queued work finished | `last_job` (`kind`, `item`, `quantity`), `finished_by` (the citizen who paid to finish it, else null) |
| `TRIBES_ELECTION_OPENED` | every citizen, and anyone an administrator places in the country while voting is open | `election_id`, `closes_at` |
| `TRIBES_ELECTION_CLOSED` | every citizen | `election_id`, `outcome`, `winner` (`id`, `username`) |
| `TRIBES_FOOD_LOW` | every citizen, when meals fall under one day | `meals`, `hours` |
| `TRIBES_COUNTRY_HUNGRY` | every citizen, when the meals run out | |
| `TRIBES_BATTLE_SOON` | every citizen, 24 hours before the end of a tournament longer than that | `ends_at` |
| `TRIBES_TOURNAMENT_FINISHED` | every citizen | `rank`, `score`, `countries`, `level` (countries sharing the rank) |

People (`applicant`, `leader`, `inviter`, `invitee`, `finished_by`) are `id`, `username`, `avatar`. Nobody is told about their own action. A received request keeps the `status` of its request: when it is answered or taken back it is marked read and pushed again. Voting marks the call to vote read, and queueing work marks the empty-queue reminder read: each then carries `done: true` and is pushed again. A player has one empty-queue reminder per tournament. The result of an election replaces its call to vote, a call to vote leaves with a citizen who leaves the country, and pending applications pass to a newly elected leader. Food notices are sent at most once every six hours per country, and a low stock is announced again only after it recovered to a full day. When a tournament finishes, its reminders that can no longer be acted on are deleted. A notification the game deletes is also taken off the pages its owner has open: the socket sends `delete.notification` with `notification_id` and the `total_unread_count` that is left. What was announced is kept in the tournament state under `notified`, which is never sent to clients. A failure to write a notification is logged and never fails the action or the sweep.

## Settlement, background jobs and accounting

`tasks.sweep_tribes` remains the single 30-second Tribes scheduler entry. It isolates each tournament transaction and respects the persistent Tribes gate. Other games' jobs and shared queues are unchanged. The lock order is tournament, game fund (for settlement), then sorted wallet owners. Production stops at the deadline; remaining reservations and buy escrow are refunded, battle resolves simultaneously, and remaining country treasury splits among current members with deterministic integer remainders.

Cumulative system revenue records land payments, opening market purchases, immigration and speed-ups. `TournamentRevenueTransfer` moves the full settled total into `GameFund` exactly once, records its tournament source and immutable ledger evidence, and never fabricates a player donation. Conservation checks include the transferred amount. See `CUTOVER.md` for historical transfers and the explicit recorded reset. Financial Tournament rows, MoneyEntry, ActionReceipt, TournamentRestart, user/wallet data and unrelated application data survive.

Run `scripts/tribes-local -m pytest thenewboston/tribes/tests thenewboston/game_rewards/tests` and `scripts/tribes-local scripts/rehearse_tribes_transition.py` against the disposable cluster. `verify_tribes` checks the new catalog, scheduler and financial receipts without moving funds. Tests for irreversible historical migrations remain historical tests; the supported cutover uses only forward migrations.
