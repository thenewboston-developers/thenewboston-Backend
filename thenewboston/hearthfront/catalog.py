"""Card definitions and tunable rules, independent of storage and controllers."""

from copy import deepcopy
from uuid import uuid4

from thenewboston.hearthfront.edition_cards import build_edition_cards

EDITION_IDS = ('hearthlands', 'oddwick', 'starfall', 'neon-nexus')
FORT_HEALTH = 25
LANE_COUNT = 4
DECK_SIZE = 24
MAX_COPIES = 2
OPENING_HAND = 4
MAX_ENERGY = 8
FATIGUE_ROUND = 10
PLAN_SECONDS = 180
MARKET_FEE_PERCENT = 5
PACK_PRICE = 100
PACK_SIZE = 5
WIN_REWARD = 10
MAX_LEVEL = 10
XP_THRESHOLDS = (0, 3, 8, 15, 24, 35, 48, 63, 80, 99)
# Cumulative permanent (max health, attack) bonuses for levels 1 through 10.
LEVEL_BONUSES = ((0, 0), (1, 0), (1, 0), (2, 0), (2, 1), (3, 1), (3, 2), (4, 2), (5, 2), (5, 3))
SURVIVAL_XP = 1
WIN_XP = 1


def _character(slug, name, play, attack_cost, attack, health, element, rarity='common', description='', ability=None):
    return {
        'id': slug,
        'definition_id': slug,
        'name': name,
        'type': 'character',
        'play_cost': play,
        'attack_cost': attack_cost,
        'base_attack': attack,
        'base_health': health,
        'element': element,
        'rarity': rarity,
        'description': description,
        'ability': ability,
    }


_CHARACTERS = [
    _character('gary-the-gnome', 'Gary the Gnome', 1, 1, 2, 3, 'nature', description='A club and a can-do attitude.'),
    _character('steve-the-goose', 'Steve the Goose', 1, 1, 3, 1, 'water', description='Furious. Nobody knows why.'),
    _character(
        'megan-the-archer', 'Megan the Archer', 2, 1, 4, 2, 'nature', description='Never misses. Rarely wears armor.'
    ),
    _character(
        'old-man-dale-the-druid',
        'Old Man Dale the Druid',
        2,
        1,
        1,
        6,
        'nature',
        description='Old roots. Kind heart. Always time for a nap.',
        ability='rest_two',
    ),
    _character(
        'big-doug-the-innkeeper',
        'Rufus the Doofus',
        3,
        1,
        1,
        9,
        'water',
        description='The barrel lid is load-bearing.',
    ),
    _character(
        'brenda-and-her-cow',
        'Brenda and Her Cow',
        3,
        1,
        1,
        8,
        'nature',
        description='Susan does the blocking. Brenda supervises.',
    ),
    _character(
        'frank-the-dwarf', 'Frank the Tank', 3, 1, 3, 5, 'fire', description='Built like a barrel. Mostly snacks.'
    ),
    _character(
        'tiffany-the-fire-witch', 'Tiffany the Fire Witch', 3, 2, 5, 3, 'fire', 'uncommon', 'Please stand back.'
    ),
    _character(
        'marcus-the-tidecaller', 'Nico the Reefrunner', 3, 2, 4, 4, 'water', 'uncommon', 'Fair winds. Unfair waves.'
    ),
    _character(
        'priya-the-storm-shaman',
        'Priya the Storm Shaman',
        3,
        2,
        5,
        3,
        'lightning',
        'uncommon',
        'A shocking conversationalist.',
    ),
    _character('bruce-the-bear', 'Bruce the Bear', 4, 2, 5, 6, 'nature', 'uncommon', 'He is a bear.'),
    _character(
        'howard-the-tax-collector',
        'Terence the Mindweaver',
        4,
        2,
        6,
        4,
        'lightning',
        'rare',
        'Your thoughts have taken a surprising turn.',
    ),
    _character(
        'linda-the-lich',
        'Linda the Lich',
        5,
        2,
        3,
        6,
        'lightning',
        'legendary',
        'She keeps old friends remarkably close.',
        'death_attack',
    ),
    _character('dennis-the-dragon', 'Dennis the Dragon', 7, 3, 7, 9, 'fire', 'legendary', 'Big wings. Manageable ego.'),
    _character(
        'wally-the-weather-watcher',
        'Wally the Weather Watcher',
        2,
        1,
        2,
        4,
        'lightning',
        'common',
        'Forecast: mostly confused.',
    ),
    _character(
        'hazel-the-hedge-knight',
        'Hazel the Hedge Knight',
        4,
        2,
        4,
        7,
        'nature',
        'rare',
        'A small knight. A very firm no.',
    ),
    _character('derek-the-damp', 'Derek the Damp', 1, 1, 1, 5, 'water', 'common', 'Armor rating: moist.'),
    _character(
        'pam-the-panhandler', 'Pam the Panhandler', 2, 1, 3, 3, 'fire', 'common', "The eggs are over easy. Pam isn't."
    ),
    _character(
        'gus-the-gas-wizard',
        'Gus the Gas Wizard',
        2,
        1,
        2,
        5,
        'nature',
        'common',
        'A powerful wind. A terrible reputation.',
    ),
    _character(
        'debbie-the-divorce-fairy',
        'Debbie the Divorce Fairy',
        2,
        1,
        3,
        3,
        'lightning',
        'common',
        'Takes half. Leaves sparks.',
    ),
    _character(
        'clive-the-clingy-goblin',
        'Clive the Clingy Goblin',
        1,
        1,
        1,
        4,
        'nature',
        'common',
        'Emotionally available. Tactically questionable.',
    ),
    _character(
        'keith-the-inconvenient',
        'Keith the Inconvenient',
        2,
        1,
        1,
        7,
        'water',
        'common',
        'Arrives sideways. Blocks everything.',
    ),
    _character(
        'sharon-the-over-sharer',
        'Sharon the Over-Sharer',
        3,
        1,
        3,
        5,
        'water',
        'uncommon',
        'Knows your secrets. Announces them.',
    ),
    _character(
        'chad-the-shirtless-paladin',
        'Chad the Shirtless Paladin',
        4,
        2,
        5,
        5,
        'fire',
        'uncommon',
        'Armor is a mindset. Pants are mandatory.',
    ),
    _character(
        'nancy-the-necromancer',
        'Nancy the Necro-Mancer',
        3,
        2,
        4,
        4,
        'lightning',
        'uncommon',
        'Raises the dead. Lowers her standards.',
    ),
    _character(
        'colin-the-unlicensed', 'Colin the Unlicensed', 2, 2, 5, 2, 'fire', 'uncommon', 'Permits are a state of mind.'
    ),
    _character(
        'boris-the-booty-inspector',
        'Boris the Booty Inspector',
        4,
        2,
        5,
        5,
        'water',
        'rare',
        'Thoroughly examines every chest.',
    ),
    _character(
        'agnes-the-passive-aggressive',
        'Agnes the Passive-Aggressive',
        4,
        1,
        3,
        8,
        'nature',
        'rare',
        'As per my last curse.',
    ),
    _character(
        'moira-the-midlife-crisis',
        'Moira the Midlife Crisis',
        5,
        2,
        6,
        5,
        'lightning',
        'rare',
        'Sold the cottage. Bought the thunder.',
    ),
]

_ITEMS = [
    {
        'id': 'healing-potion',
        'definition_id': 'healing-potion',
        'name': 'Healing Potion',
        'type': 'item',
        'item_type': 'heal',
        'play_cost': 1,
        'amount': 3,
        'rarity': 'common',
        'description': "Bottled by the keep's most optimistic herbalist.",
    },
    {
        'id': 'rage-brew',
        'definition_id': 'rage-brew',
        'name': 'Rage Brew',
        'type': 'item',
        'item_type': 'boost',
        'play_cost': 1,
        'amount': 2,
        'rarity': 'common',
        'description': "The tavern's least relaxing refreshment.",
    },
    {
        'id': 'ward',
        'definition_id': 'ward',
        'name': 'Ward',
        'type': 'item',
        'item_type': 'shield',
        'play_cost': 1,
        'amount': 3,
        'rarity': 'common',
        'description': 'A little charm for very large problems.',
    },
]

# These workshop items are collectible and tradeable, but do not alter existing
# pack odds or the authored AI item pool.
for _slug, _name, _effect, _amount, _cost, _description in (
    ('field-bandage', 'Field Bandage', 'heal', 2, 1, 'A clean strip of linen and a reassuringly confident knot.'),
    (
        'trail-rations',
        'Trail Rations',
        'heal',
        5,
        2,
        'A sturdy lunch for adventurers who forgot to pack a sensible one.',
    ),
    ('whetstone', 'Whetstone', 'boost', 1, 1, 'A little patience puts an edge on even the humblest blade.'),
    (
        'bark-buckler',
        'Bark Buckler',
        'shield',
        2,
        1,
        'Forest scraps, tightly bound, with room for a hopeful coat of arms.',
    ),
    ('mending-wrap', 'Mending Wrap', 'heal', 4, 1, 'Herb-steeped linen. The knot is almost certainly medicinal.'),
    ('amber-edge', 'Amber Edge', 'boost', 3, 2, 'A resin polish that gives humble steel a briefly heroic shine.'),
    (
        'moonwell-flask',
        'Moonwell Flask',
        'heal',
        7,
        2,
        'A moonlit remedy for adventurers who overestimated themselves.',
    ),
    (
        'moonweave-mantle',
        'Moonweave Mantle',
        'shield',
        6,
        2,
        'Moon-dusted threads hold fast when courage starts to fray.',
    ),
):
    _ITEMS.append(
        {
            'id': _slug,
            'definition_id': _slug,
            'name': _name,
            'type': 'item',
            'item_type': _effect,
            'play_cost': _cost,
            'amount': _amount,
            'rarity': 'common',
            'description': _description,
            'craft_only': True,
        }
    )

for _card in _CHARACTERS + _ITEMS:
    _card['edition_id'] = 'hearthlands'
_EDITION_CARDS = build_edition_cards(_character)
CARD_DEFINITIONS = {card['definition_id']: card for card in _CHARACTERS + _ITEMS + _EDITION_CARDS}
# Historical card copies and snapshots still need their original combat values.
# These definitions never enter the public catalog, packs, starters, or AI decks.
_RETIRED_DEFINITIONS = {'kevin': _character('kevin', 'Kevin', 5, 1, 6, 7, 'nature', 'legendary', 'Pitchfork.')}
_RETIRED_DEFINITIONS['kevin']['edition_id'] = 'hearthlands'
CHARACTER_IDS = tuple(card['definition_id'] for card in CARD_DEFINITIONS.values() if card['type'] == 'character')
ITEM_IDS = tuple(card['definition_id'] for card in CARD_DEFINITIONS.values() if card['type'] == 'item')
STARTER_IDS = tuple(card['definition_id'] for card in _CHARACTERS[:12])
LEGACY_DISPLAY_NAMES = {
    'big-doug-the-innkeeper': 'Big Doug the Innkeeper',
    'frank-the-dwarf': 'Frank the Dwarf',
    'marcus-the-tidecaller': 'Marcus the Tidecaller',
    'howard-the-tax-collector': 'Howard the Tax Collector',
}


def normalize_display_names(value):
    """Refresh saved display text without changing card-copy or definition IDs."""
    if isinstance(value, list):
        return [normalize_display_names(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: normalize_display_names(item) for key, item in value.items()}
    for key in ('name', 'card_name', 'target_name', 'message'):
        if isinstance(result.get(key), str):
            for definition_id, previous_name in LEGACY_DISPLAY_NAMES.items():
                result[key] = result[key].replace(previous_name, CARD_DEFINITIONS[definition_id]['name'])
    # Archived logs keep their actual battle events, with current terminology.
    if result.get('type') == 'death' and result.get('card_name') and 'disintegrates' in result.get('message', ''):
        result['message'] = f'{result["card_name"]} falls.'
    if isinstance(result.get('description'), str):
        result['description'] = result['description'].replace('Healing persists.', 'During this battle.')
    if result.get('definition_id') in LEGACY_DISPLAY_NAMES:
        definition = CARD_DEFINITIONS[result['definition_id']]
        result['name'] = definition['name']
    # Current lore belongs in old battle snapshots too. Combat state, ability
    # IDs, copy IDs, and saved data stay intact; only display text is refreshed.
    definition = CARD_DEFINITIONS.get(result.get('definition_id'))
    if definition and 'description' in result:
        result['description'] = definition['description']
    return result


def level_for_xp(xp):
    return min(MAX_LEVEL, 1 + sum(xp >= threshold for threshold in XP_THRESHOLDS[1:]))


def _definition_for_copy(definition_id):
    """Read an existing copy, including retired definitions used in old battles."""
    if definition_id in CARD_DEFINITIONS:
        return CARD_DEFINITIONS[definition_id]
    return _RETIRED_DEFINITIONS[definition_id]


def edition_id(definition_id):
    """Return a card's ownership edition, including readable retired copies."""
    return _definition_for_copy(definition_id)['edition_id']


def edition_definition_ids(edition):
    if edition not in EDITION_IDS:
        raise ValueError('Unknown edition.')
    return tuple(key for key, card in CARD_DEFINITIONS.items() if card['edition_id'] == edition)


def edition_character_ids(edition):
    return tuple(key for key in edition_definition_ids(edition) if CARD_DEFINITIONS[key]['type'] == 'character')


def pack_definition_ids(edition):
    return tuple(key for key in edition_definition_ids(edition) if not CARD_DEFINITIONS[key].get('craft_only'))


def edition_item_ids(edition, *, include_craft_only=True):
    return tuple(
        key
        for key in edition_definition_ids(edition)
        if CARD_DEFINITIONS[key]['type'] == 'item'
        and (include_craft_only or not CARD_DEFINITIONS[key].get('craft_only'))
    )


def stats_for_level(definition_id, level=1):
    definition = _definition_for_copy(definition_id)
    health_bonus, attack_bonus = LEVEL_BONUSES[min(MAX_LEVEL, max(1, int(level))) - 1]
    return {
        'max_health': definition['base_health'] + health_bonus,
        'attack': definition['base_attack'] + attack_bonus,
    }


def make_card(definition_id, card_id=None, starter=False, health=None, xp=0, level=None):
    """Create a JSON-safe owned card. IDs identify copies, never definitions."""
    definition = deepcopy(_definition_for_copy(definition_id))
    definition.update(id=str(card_id or uuid4()), starter=bool(starter), xp=max(0, int(xp)), battles=0, wins=0)
    if definition['type'] == 'character':
        level = min(MAX_LEVEL, max(1, level_for_xp(xp) if level is None else int(level)))
        definition.update(level=level, **stats_for_level(definition_id, level))
        definition['health'] = (
            definition['max_health'] if health is None else max(0, min(int(health), definition['max_health']))
        )
    return definition


def starter_cards():
    """A permanently reusable, untradeable 24-character starter deck."""
    return [make_card(definition_id, starter=True) for definition_id in STARTER_IDS for _ in range(MAX_COPIES)]


def serialize_catalog():
    result = []
    for definition in CARD_DEFINITIONS.values():
        card = deepcopy(definition)
        if card['type'] == 'character':
            card.update(stats_for_level(card['definition_id']))
            card['health'] = card['max_health']
        result.append(card)
    return result
