"""Hearthfront economy and timers; these coins are separate from site currencies."""

BATTLE_PACK_PRICE = 100
BATTLE_PACK_SIZE = 5
BATTLE_MARKET_FEE_PERCENT = 5
BATTLE_PLAN_SECONDS = 180
# Hearthfront-only game coins credited to the player's game account for every battle victory.
BATTLE_WIN_REWARD = 10

# Initial alliance/forge playtest values. Special crafting requires exposure
# in Ready for war; neither peaceful time nor an active war advances it.
BATTLE_ALLIANCE_MINIMUM_BANK = 200
BATTLE_ALLIANCE_FORGE_TIERS = [200, 1000, 3000]
BATTLE_ALLIANCE_READY_EXIT_SECONDS = 3600
BATTLE_ALLIANCE_WAR_IDLE_SECONDS = 24 * 60 * 60
BATTLE_ALLIANCE_WAR_MAX_SECONDS = 72 * 60 * 60
BATTLE_ALLIANCE_COOLDOWN_SECONDS = 24 * 60 * 60
BATTLE_CRAFT_SUPPLY_PRICES = {'herbs': 3, 'ore': 6, 'essence': 12, 'linen': 4, 'resin': 8, 'moonstone': 15}
BATTLE_CRAFT_DROP_CHANCE = 0.5
BATTLE_CRAFT_DROP_WEIGHTS = {'herbs': 60, 'ore': 30, 'essence': 10}
BATTLE_CRAFT_PERSONAL_SECONDS = 60
BATTLE_CRAFT_RAGE_SECONDS = 300
BATTLE_CRAFT_WARD_SECONDS = 900

HEARTHFRONT_TRANSFER_FEE = 1
