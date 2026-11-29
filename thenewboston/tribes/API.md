# Tribes API contract

GET `/api/tribes/tournaments` returns up to 100 public tournament summaries, newest first. Optional `before` selects older IDs. Summary: `{id,title,cover_image,status,starts_at,ends_at,max_players,player_count,is_participant}`. Status is `upcoming`, `active`, or `finished`.
GET `/api/tribes/catalog` returns the public rules catalog directly (the same object as `state.catalog`), requires no authentication or tournament ID, and does not create or advance tournaments.

`cover_image` is an absolute public URL or `null`. Administrators can upload, replace, or clear a tournament cover in the tournament form before kickoff. Uploads accept JPEG, PNG, or WebP up to 10 MB and 25 million pixels; images preserve their aspect ratio, fit within 1600×1600, and are stored as JPEG under unique names. Saving other settings without an upload retains the cover.

GET `/api/tribes/state?tournament_id=123` returns the selected game's state. Game operations require an explicit tournament ID; there is no default game and no automatically created game.

Only administrators create tournaments, enroll existing site users, and assign tribes/captains through Django admin. Users may belong to multiple tournaments and at most one tribe in each. Enrollment can precede tribe assignment. Capacity counts enrolled users. Each tribe has up to eight members; administrators must finish assignment before the scheduled start. All setup and scheduling changes lock at the start time. Empty tournaments still follow their schedule; unassigned enrolled users remain spectators. The default playing duration is seven days, independently configurable per tournament. There are no public creation, application, invitation, join, or leave actions.
POST `/api/tribes/actions` authenticated `{tournament_id,request_id:UUID,action,...fields}`. All POSTs return fresh state below, retries reuse the UUID and exact payload. Errors use the app’s standard `[{code, message}]` shape (some authentication errors may use `{detail}`); 409 for a reused UUID with a different payload within the same tournament and actor. UUID scope is `(tournament_id, actor_id, request_id)`. IDs are numbers except player dictionary keys. Timestamps ISO UTC.

State:

```
{
 tournament:{id,title,cover_image:string|null,status:'upcoming'|'active'|'finished',starts_at,ends_at,max_players,player_count,is_participant}, server_time,
 catalog:{land:{forest:{resource:'timber',price:40},...},recipes:{lumber:{inputs:{timber:2},seconds:120,facility:null},...},units:{infantry:{damage:10,range:1},...},defenses:{barricade:30,stone_wall:100},buildings:{...},items:string[],trade_items:string[],market_items:string[],work_order_items:string[],max_members:8,queue_seconds:86400,gather_capacity:5,unit_capacity:100,building_capacity:3,currency:'TNB',gather_rate:10,reactions:string[]},
 viewer: null | {id,username,avatar:string|null,tribe_id:number|null,is_participant:boolean,wallet_balance:number,inventory:{item:quantity},production:{item:quantity},experience:{item:quantity}},
 tribes:[{id,name,emblem,emblem_image:string|null,color,description,motto,founder_id,members:[{id,username,avatar:string|null}], treasury:number|null,inventory:object|null}],
 plots:[{id,x,y,terrain,tribe_id:number|null,price,buildings:string[]}],
 jobs:[{id,user_id,tribe_id,kind:'gather'|'craft'|'build',item,quantity,completed,plot_id,start_at,end_at,status:'queued'|'working'|'completed'|'cancelled',source:'personal'|'tribe',destination:'personal'|'tribe'|null}],
 units:[{id,tribe_id,controller_id,item,quantity,plot_id,target_id:number|null (omitted for rivals),valid_target_ids:number[]}],
 listings:[{id,kind:'sell'|'buy',item,quantity,price,user_id:null|number,tribe_id:null|number,account:'personal'|'tribe'}],
 messages:[{id,from_tribe_id,to_tribe_id,user_id,username,avatar:string|null,text,created_at,edited_at:string|null,deleted_at:string|null,reactions:[{emoji,user_ids:number[]}]}],
 work_orders:[{id,tribe_id,title,item,quantity,contributed,description,status:'open'|'completed'|'cancelled'}],
 activity:[{id,tribe_id,user_id,username,avatar:string|null,text,created_at}],
 battle:null|{standings:[{tribe_id,name,outgoing,incoming,raw_incoming,blocked,defense,score,rank,attacks:[]}],attacks:[{unit_id,tribe_id,target_id,controller_id,raw_damage,effective_damage}]}
}
```
`jobs` contains own tribe full jobs plus rivals military production only. `messages` is private tribe chat and correspondence involving own tribe. `work_orders` and activity own tribe only. Public finished battle/targets; private inventories/messages stay private after tournament. Treasury is actual TNB: no grants. End-of-tournament treasury divided equally among locked members, remainder to lowest IDs; buy order escrows refunded. Real app balances persist. System land/opening-stock payments remain permanently recorded as tournament revenue.

Every `avatar` is the player's current profile picture (an address, or null without one), read when the response is built rather than stored in the tournament. `emblem_image` is the address of the tribe's uploaded emblem, or null; `emblem` is the older emoji/text emblem, kept as the fallback for tribes without a picture.

Emblem upload: POST `/api/tribes/emblem` authenticated multipart `{tournament_id, image}` returns fresh state. Captain of a tribe in that tournament only, while the tournament is upcoming or active. The image must be exactly 512x512 pixels, the same rule as currency logos. A new upload replaces the previous emblem.

Accounts: every `source`, `destination` and `account` field is `personal` or `tribe`. The one exception is a job's `destination`, which is `null` when the job makes a building, a military unit or a defense: those stand on the job's `plot_id` and never enter a pack or warehouse. Players never see those words. Goods in `personal` are in the player's **pack** and goods in `tribe` are in the **warehouse**; TNB in `personal` is in the player's **wallet** and TNB in `tribe` is in the **treasury**. Activity entries and error messages use those four names ("their pack" in the activity record, "your pack" in errors).

Actions (flat fields besides common envelope):

- treasury_deposit / treasury_withdraw: amount
- purchase_land: plot_id (treasury pays)
- queue: kind, plot_id, item (craft/build), quantity (craft; build=1), hours (gather 1..12), source (personal|tribe, default tribe), destination (personal|tribe, default tribe). Optional target_id preassigns military production targets; new completed units inherit it. All non-gather inputs reserved at queue time. Facilities required when queuing. A tribe has at most one furnace and one workshop (the buildings whose catalog `resource` is null): building one is rejected when the tribe already has it or a member has one queued, on any plot. Every other building is limited to one per plot. Up to 24h future worker time. Buildings/units/defenses are placed on the plot, so `destination` is ignored for them and their jobs report `destination: null`; everything else is deposited in the destination inventory. Gathering progressive hourly fractions, craft per completed item. Materials for unfinished items returned on cancellation.
- cancel_job: job_id (own worker). The worker's jobs that have not started move up to close the gap, each keeping its length. If that would put a gathering job on a deposit that already has five workers at the earlier time, the rest of the queue keeps its times instead.
- move_job: job_id, before_job_id (optional). Reorders the worker's own queue. Only jobs with status `queued` (not started) can be moved or named as `before_job_id`; the job goes directly in front of `before_job_id`, or last when it is omitted or null. Afterwards the unstarted jobs run back to back in the new order, starting when the work under way ends (or now), and `start_at`/`end_at` change to match. Lengths, quantities and reserved materials stay as queued. Rejected with nothing changed when a gathering job would land on a deposit that has five workers at its new time. Not written to the activity record.
- transfer_items: item,quantity,source (personal|tribe), destination (personal|tribe), recipient_user_id (for personal, default self), recipient_tribe_id (for tribe, default own). Personal recipient must be own teammate. Own personal <-> tribe and tribe -> other tribe supported.
- transfer_tnb: amount,recipient_tribe_id (from own treasury)
- create_listing: kind (sell|buy),item,quantity,price,account (personal|tribe). Buy escrow TNB; sell escrow goods.
- fill_listing: listing_id,quantity,account (personal|tribe). For sell pays & receives goods; for buy supplies goods & receives TNB. Cannot fill own listing.
- cancel_listing: listing_id (creator; escrow returned). Military sale: create_listing accepts infantry/catapult/trebuchet/barricade/stone_wall with unit_id and quantity (current controller only, sell only). Military fill_listing requires plot_id owned by buyer; control passes to buyer and target clears. Listed units reserve original plot capacity until sold/cancelled. catalog.market_items includes these units in addition to trade_items.
- deploy: unit_id,plot_id,target_id (null clears; controller only)
- transfer_unit: unit_id,recipient_user_id,plot_id (recipient roster owns destination; clears target, entire batch)
- message: text,to_tribe_id (own tribe for private chat; another tribe for diplomatic mail)
- edit_message: message_id,text (author only). Replaces the text and sets `edited_at`; sending the text it already has changes nothing.
- delete_message: message_id (author only). The entry stays in the conversation with `text` emptied, `reactions` cleared and `deleted_at` set; the words are removed from the tournament for good. A deleted message cannot be edited, deleted again or reacted to.
- react_message: message_id,emoji (one of `catalog.reactions`). Any member of either tribe in the conversation. Sending an emoji the player already put on the message takes it back. `reactions` lists each emoji in the order it was first used with the IDs of the players who chose it. Not written to the activity record.
- The three message actions work the same in tribe chat and in letters to another tribe, before and during play, and lock with everything else when the tournament ends. A message of a conversation the player's tribe is not part of answers 404, the same as a missing one. Messages sent before these actions existed are returned with `edited_at: null`, `deleted_at: null` and `reactions: []`.
- Work orders are called projects everywhere a player reads about them (the interface, activity entries, error messages); only the action and field names keep `work_order`.
- create_work_order: title,description,item,quantity. catalog.work_order_items includes military/defenses/buildings, whose progress is tracked automatically from subsequent tribe production. Materials/tools use explicit stockpile contributions. A furnace or workshop can only be asked for with quantity 1, and not once the tribe has one.
- cancel_work_order: work_order_id (any member; returns partial project escrow to warehouse)
- contribute_work_order: work_order_id,quantity,source (personal|tribe; goods reserved to project and count toward completed contribution)

MVP crafting entries include all material refinements, tools, infantry/catapult/trebuchet, barricade/stone_wall, lumber_camp/mine/farm/quarry_building/furnace/workshop. Resource specialization +1/hour per100 produced up to +5, equipment pickaxe/axe +5/hour (held personal or warehouse), matching building +10/hour; base10/hour. A furnace or workshop serves the whole tribe from any plot, one of each per tribe; the other buildings add +10/hour on their own plot, one of a kind per plot. Buildings max3 per plot, military max100 units per plot; gathering max5 simultaneous workers.

Activity history: GET `/api/tribes/activity?tournament_id=123&before=456` authenticated own historical tribe only, returns `{results: Activity[], next_before: number|null}` latest100 descending. Omit before for first page; use final state.activity ID to load older dashboard records. GET `/api/tribes/tournaments?before=123` returns older100 tournaments for permanent history browsing.

Correspondence history: GET `/api/tribes/messages?tournament_id=123&before=456` returns `{results: Message[], next_before: number|null}` with the latest100 accessible messages in descending ID order. Only the viewer’s tribe as sender or recipient may read the thread, even after the tournament ends. `state.messages` remains chronological (ascending) latest200; use its minimum ID to retrieve older messages.
