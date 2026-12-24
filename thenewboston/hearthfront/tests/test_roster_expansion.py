"""The thirteen-card expansion uses the existing collection and battle rules."""

import random
from collections import Counter
from unittest.mock import patch

import pytest
from django.test import Client

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.models import WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle

ROSTER = (
    ('derek-the-damp', 'Derek the Damp', (1, 1, 1, 5), 'water', 'common', 'Armor rating: moist.'),
    ('pam-the-panhandler', 'Pam the Panhandler', (2, 1, 3, 3), 'fire', 'common', "The eggs are over easy. Pam isn't."),
    (
        'gus-the-gas-wizard',
        'Gus the Gas Wizard',
        (2, 1, 2, 5),
        'nature',
        'common',
        'A powerful wind. A terrible reputation.',
    ),
    (
        'debbie-the-divorce-fairy',
        'Debbie the Divorce Fairy',
        (2, 1, 3, 3),
        'lightning',
        'common',
        'Takes half. Leaves sparks.',
    ),
    (
        'clive-the-clingy-goblin',
        'Clive the Clingy Goblin',
        (1, 1, 1, 4),
        'nature',
        'common',
        'Emotionally available. Tactically questionable.',
    ),
    (
        'keith-the-inconvenient',
        'Keith the Inconvenient',
        (2, 1, 1, 7),
        'water',
        'common',
        'Arrives sideways. Blocks everything.',
    ),
    (
        'sharon-the-over-sharer',
        'Sharon the Over-Sharer',
        (3, 1, 3, 5),
        'water',
        'uncommon',
        'Knows your secrets. Announces them.',
    ),
    (
        'chad-the-shirtless-paladin',
        'Chad the Shirtless Paladin',
        (4, 2, 5, 5),
        'fire',
        'uncommon',
        'Armor is a mindset. Pants are mandatory.',
    ),
    (
        'nancy-the-necromancer',
        'Nancy the Necro-Mancer',
        (3, 2, 4, 4),
        'lightning',
        'uncommon',
        'Raises the dead. Lowers her standards.',
    ),
    ('colin-the-unlicensed', 'Colin the Unlicensed', (2, 2, 5, 2), 'fire', 'uncommon', 'Permits are a state of mind.'),
    (
        'boris-the-booty-inspector',
        'Boris the Booty Inspector',
        (4, 2, 5, 5),
        'water',
        'rare',
        'Thoroughly examines every chest.',
    ),
    (
        'agnes-the-passive-aggressive',
        'Agnes the Passive-Aggressive',
        (4, 1, 3, 8),
        'nature',
        'rare',
        'As per my last curse.',
    ),
    (
        'moira-the-midlife-crisis',
        'Moira the Midlife Crisis',
        (5, 2, 6, 5),
        'lightning',
        'rare',
        'Sold the cottage. Bought the thunder.',
    ),
)
SLUGS = tuple(row[0] for row in ROSTER)


@pytest.mark.parametrize('slug,name,stats,element,rarity,flavor', ROSTER, ids=SLUGS)
def test_expansion_characters_have_requested_values_and_resolve_normal_attacks(
    slug, name, stats, element, rarity, flavor
):
    definition = catalog.CARD_DEFINITIONS[slug]
    assert definition['name'] == name
    assert tuple(definition[key] for key in ('play_cost', 'attack_cost', 'base_attack', 'base_health')) == stats
    assert (definition['element'], definition['rarity'], definition['description']) == (element, rarity, flavor)
    assert definition['type'] == 'character' and definition['ability'] is None
    card = catalog.make_card(slug)
    assert card['starter'] is False and card['xp'] == 0 and card['level'] == 1
    state = battle()
    state['sides']['player']['hand'] = [card]
    plan = {'placements': [{'card_id': card['id'], 'lane': 1}], 'orders': {card['id']: 'attack'}}
    assert engine.validate_plan(state, 'player', plan)['energy_spent'] == stats[0] + stats[1]
    result = engine.resolve_round(state, plan, {})
    assert result['sides']['opponent']['fort'] == catalog.FORT_HEALTH - stats[2]
    assert result['sides']['player']['lanes'][1]['health'] == stats[3]
    assert not any(event['type'] == 'ability' for event in result['log'])


def test_expansion_is_appended_without_changing_starters_legendaries_or_retirement():
    assert catalog.edition_character_ids('hearthlands')[-13:] == SLUGS
    assert catalog.CHARACTER_IDS[14:16] == ('wally-the-weather-watcher', 'hazel-the-hedge-knight')
    assert len(catalog.edition_definition_ids('hearthlands')) == 40
    assert len(catalog.edition_character_ids('hearthlands')) == 29
    assert len(catalog.edition_item_ids('hearthlands', include_craft_only=False)) == 3
    assert not set(SLUGS) & set(catalog.STARTER_IDS)
    starters = catalog.starter_cards()
    assert len(starters) == 24 and all(card['starter'] for card in starters)
    assert Counter(card['definition_id'] for card in starters) == Counter({slug: 2 for slug in catalog.STARTER_IDS})
    assert {
        slug
        for slug, definition in catalog.CARD_DEFINITIONS.items()
        if definition['rarity'] == 'legendary' and definition['edition_id'] == 'hearthlands'
    } == {
        'linda-the-lich',
        'dennis-the-dragon',
    }
    assert 'kevin' not in catalog.CARD_DEFINITIONS and 'kevin' not in catalog.CHARACTER_IDS
    assert catalog.make_card('kevin')['name'] == 'Kevin'
    assert Counter(catalog.CARD_DEFINITIONS[slug]['rarity'] for slug in SLUGS) == {
        'common': 6,
        'uncommon': 4,
        'rare': 3,
    }


def test_every_expansion_character_is_eligible_for_generated_ai_decks():
    seen = set()
    for index, chunk in enumerate((SLUGS[:9], SLUGS[9:])):
        selected = list(chunk) + list(catalog.STARTER_IDS[: 9 - len(chunk)])
        rng = random.Random(50 + index)
        with patch.object(rng, 'sample', return_value=selected) as choose:
            cards = engine.generate_opponent_cards(rng)
        population, sample_size = choose.call_args.args
        assert set(SLUGS).issubset(population) and sample_size == 9
        assert Counter(card['definition_id'] for card in cards) == Counter(
            {slug: 2 for slug in selected + list(catalog.edition_item_ids('hearthlands', include_craft_only=False))}
        )
        assert len(cards) == 24
        assert engine.new_match(catalog.starter_cards(), cards, random.Random(9))['status'] == 'active'
        seen.update(card['definition_id'] for card in cards)
    assert set(SLUGS).issubset(seen)


@pytest.mark.django_db
def test_all_expansion_cards_can_be_purchased_in_weighted_packs_and_are_publicly_listed():
    player = create_player('expansion-buyer', 'Castle!Company!32871')
    original_deck = list(player.deck)
    services.grant_coins(player.user.username, 300, reason='Expansion pack regression test')
    selections = iter([*SLUGS, *SLUGS[:2]])

    def choose(definitions, *, weights, k):
        by_slug = {definition['definition_id']: definition for definition in definitions}
        weighted = dict(zip(by_slug, weights, strict=True))
        assert set(SLUGS).issubset(by_slug) and 'kevin' not in by_slug
        for slug in SLUGS:
            assert weighted[slug] == {'common': 8, 'uncommon': 4, 'rare': 2}[by_slug[slug]['rarity']]
        return [by_slug[next(selections)] for _ in range(k)]

    with patch('thenewboston.hearthfront.services.secrets.SystemRandom') as source:
        source.return_value.choices.side_effect = choose
        purchased = [card for _ in range(3) for card in services.buy_pack(player)['cards']]
    assert {card['definition_id'] for card in purchased} == set(SLUGS)
    assert all(not card['starter'] and card['xp'] == 0 and card['level'] == 1 for card in purchased)
    assert player.cards.filter(starter=False).count() == 15
    assert player.cards.filter(starter=True).count() == 24
    player.refresh_from_db()
    player.account.refresh_from_db()
    assert player.deck == original_deck and player.account.balance == 0
    assert list(WalletEvent.objects.filter(player=player, kind='pack').values_list('amount', flat=True)) == [-100] * 3
    response = Client().get('/api/hearthfront/catalog')
    assert response.status_code == 200
    public = {card['definition_id']: card for card in response.json()['cards']}
    assert len(public) == 136 and set(SLUGS).issubset(public)
    for slug, name, *_rest in ROSTER:
        assert public[slug]['name'] == name
