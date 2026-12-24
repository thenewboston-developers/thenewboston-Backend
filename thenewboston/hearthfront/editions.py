"""Edition identity and the authored five-stage campaign, independent of storage."""

from .engine import BOSS_ABILITIES

FOUNDING_EDITION = 'hearthlands'
STAGE_COUNT = 5
# Each chapter's stage-five boss has one signature rule.
CHAPTER_BOSSES = {
    'oddwick': 'grand_finale',
    'starfall': 'orbital_barrier',
    'neon-nexus': 'neural_surge',
}

EDITIONS = {
    'hearthlands': {
        'id': 'hearthlands',
        'name': 'Old Boston',
        'chapter_name': None,
        'description': 'The familiar faces, unlikely heroes, and woodland keeps where every collection begins.',
        'crest_name': 'Old Boston Crest',
        'theme': 'hearthlands',
        'order': 0,
        'required_crest_id': None,
    },
    'oddwick': {
        'id': 'oddwick',
        'name': 'Oddwick',
        'chapter_name': 'The Oddwick Parade',
        'description': 'Follow the impossible parade through a town where the snacks have opinions.',
        'crest_name': 'Oddwick Crest',
        'theme': 'oddwick',
        'order': 1,
        'required_crest_id': 'hearthlands',
    },
    'starfall': {
        'id': 'starfall',
        'name': 'Starfall',
        'chapter_name': 'Visitors from Starfall',
        'description': 'Make first contact with a wonderfully peculiar delegation from beyond the stars.',
        'crest_name': 'Starfall Crest',
        'theme': 'starfall',
        'order': 2,
        'required_crest_id': 'oddwick',
    },
    'neon-nexus': {
        'id': 'neon-nexus',
        'name': 'Neon Nexus',
        'chapter_name': 'The Neon Awakening',
        'description': 'Enter a city of self-aware machines, brilliant ideas, and extremely questionable upgrades.',
        'crest_name': 'Neon Nexus Crest',
        'theme': 'neon-nexus',
        'order': 3,
        'required_crest_id': 'starfall',
    },
}

# Rarity composition improves within an edition; editions themselves share the
# same stat budget. Low-cost characters remain present even in the boss deck.
STAGE_DECKS = (
    {'common': 9, 'uncommon': 0, 'rare': 0, 'legendary': 0},
    {'common': 7, 'uncommon': 2, 'rare': 0, 'legendary': 0},
    {'common': 5, 'uncommon': 3, 'rare': 1, 'legendary': 0},
    {'common': 4, 'uncommon': 3, 'rare': 2, 'legendary': 0},
    {'common': 3, 'uncommon': 3, 'rare': 2, 'legendary': 1},
)
STAGE_LEVELS = (1, 1, 2, 2, 3)

_STAGES = {
    'oddwick': (
        ('A Very Strange Welcome', 'The Welcome Wagon', "Meet the parade's eager, inexpensive troublemakers."),
        ('The Snack Counter', 'The Midnight Diner', 'Find your opening among a sturdier cast of curious snacks.'),
        (
            'A Questionable Recipe',
            'The Recipe Committee',
            'Adapt as capable oddballs and a rare guest join the procession.',
        ),
        (
            'The Backwards Ballroom',
            'The Ballroom Regulars',
            'Break through a confident ensemble with a few dangerous surprises.',
        ),
        ('The Impossible Parade', 'The Grand Marshal', "Defeat the parade's finest to earn the Oddwick Crest."),
    ),
    'starfall': (
        (
            'First Contact',
            'The Landing Party',
            "Learn the visitors' habits before the rest of their delegation arrives.",
        ),
        ('The Crater Market', 'The Cosmic Traders', 'Outmaneuver a better-equipped band of interstellar travelers.'),
        (
            'Unusual Diplomacy',
            'The Diplomatic Mission',
            'Make your case against experienced envoys and a rare specialist.',
        ),
        (
            'The Moonlit Assembly',
            'The Orbital Assembly',
            'Hold your ground against a carefully assembled alien delegation.',
        ),
        ('An Audience with the Stars', 'The Starfall Council', 'Win the final audience and claim the Starfall Crest.'),
    ),
    'neon-nexus': (
        ('Boot Sequence', 'The Early Adopters', "Meet the city's enthusiastic first-generation machines."),
        ('A Minor Upgrade', 'The Upgrade Crew', 'Solve a lineup with more capable hardware and fewer loose screws.'),
        (
            'The Thinking District',
            'The Research Collective',
            'Challenge intelligent specialists and an unusual breakthrough.',
        ),
        (
            'Permission to Dream',
            'The Dreaming Network',
            'Face a coordinated network of increasingly accomplished machines.',
        ),
        (
            'The Neon Awakening',
            'The Nexus Intelligence',
            'Overcome the awakened network to earn the Neon Nexus Crest.',
        ),
    ),
}


def boss_ability(edition_id):
    """Player-facing rules for a chapter boss; numbers come from the engine."""
    ability = CHAPTER_BOSSES.get(edition_id)
    if ability is None:
        return None
    rules = BOSS_ABILITIES[ability]
    amount = rules['amount']
    if ability == 'grand_finale':
        summary = f'At {rules["threshold"]} fort health, every enemy gains +{amount} Attack.'
        description = (
            f"When the boss fort ends a round at {rules['threshold']} health or less, the parade's finale "
            f'begins: every enemy character gains +{amount} Attack for the rest of the battle, including '
            'characters played afterward. It happens once.'
        )
    elif ability == 'orbital_barrier':
        summary = f'One enemy lane is shielded each round: your attacks there deal {amount} less.'
        description = (
            'A barrier covers one enemy lane, starting with lane 1 and moving one lane right each round. '
            f'Your attacks in that lane deal {amount} less damage, to characters and the fort alike.'
        )
    else:
        summary = f'Every second round, the fort strikes your highest-Attack character for {amount}.'
        description = (
            'The fort charges on odd rounds. On rounds 2, 4, 6, and so on, it strikes your character with '
            f'the highest Attack for {amount} damage (leftmost on a tie). Guard halves the strike and Ward '
            'absorbs it.'
        )
    return {'id': ability, 'name': rules['name'], 'summary': summary, 'description': description}


def chapter_stages(edition_id):
    return [
        {
            'number': number,
            'name': name,
            'opponent_name': opponent,
            'description': description,
            'is_boss': number == STAGE_COUNT,
            'opponent_level': STAGE_LEVELS[number - 1],
            'boss_ability': boss_ability(edition_id) if number == STAGE_COUNT else None,
        }
        for number, (name, opponent, description) in enumerate(_STAGES.get(edition_id, ()), 1)
    ]


def edition_metadata(edition_id):
    edition = dict(EDITIONS[edition_id])
    edition.update(
        image_url=(
            '/static/hearthfront/images/world/woodland-keep-hero.png'
            if edition_id == FOUNDING_EDITION
            else f'/static/hearthfront/images/editions/{edition_id}-hero.webp'
        ),
        crest_image_url=f'/static/hearthfront/images/crests/{edition_id}.svg',
    )
    return edition
