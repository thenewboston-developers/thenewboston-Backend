"""New collectibles enter ordinary packs and battles without replacing starters."""

import random
from unittest.mock import patch

import pytest
from django.test import Client

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle, card

NEW_CHARACTERS = (
    (
        'wally-the-weather-watcher',
        'Wally the Weather Watcher',
        'lightning',
        'common',
        2,
        1,
        2,
        4,
        'Forecast: mostly confused.',
    ),
    (
        'hazel-the-hedge-knight',
        'Hazel the Hedge Knight',
        'nature',
        'rare',
        4,
        2,
        4,
        7,
        'A small knight. A very firm no.',
    ),
)


@pytest.mark.parametrize('slug,name,element,rarity,play,attack_cost,attack,health,flavor', NEW_CHARACTERS)
def test_new_collectibles_have_exact_requested_stats_without_new_abilities(
    slug, name, element, rarity, play, attack_cost, attack, health, flavor
):
    definition = catalog.CARD_DEFINITIONS[slug]
    assert definition == {
        'id': slug,
        'definition_id': slug,
        'edition_id': 'hearthlands',
        'name': name,
        'type': 'character',
        'play_cost': play,
        'attack_cost': attack_cost,
        'base_attack': attack,
        'base_health': health,
        'element': element,
        'rarity': rarity,
        'description': flavor,
        'ability': None,
    }
    owned = catalog.make_card(slug)
    assert owned['starter'] is False
    assert (owned['attack'], owned['health'], owned['max_health'], owned['level']) == (attack, health, health, 1)
    assert next(value for value in catalog.serialize_catalog() if value['definition_id'] == slug)['name'] == name


def test_two_appended_collectibles_do_not_enter_or_replace_the_starter_deck():
    added = tuple(row[0] for row in NEW_CHARACTERS)
    assert catalog.CHARACTER_IDS[14:16] == added
    assert not set(added) & set(catalog.STARTER_IDS)
    starters = catalog.starter_cards()
    assert len(starters) == 24 and len(catalog.STARTER_IDS) == 12
    assert all(value['starter'] and value['definition_id'] not in added for value in starters)
    assert {value['definition_id'] for value in starters} == set(catalog.STARTER_IDS)


def test_generated_ai_decks_can_include_both_new_characters_under_normal_copy_limits():
    rng = random.Random(51)
    selected = [row[0] for row in NEW_CHARACTERS] + list(catalog.CHARACTER_IDS[:7])
    with patch.object(rng, 'sample', return_value=selected) as choose:
        cards = engine.generate_opponent_cards(rng)
    population, sample_size = choose.call_args.args
    assert sample_size == 9 and set(selected).issubset(population)
    assert len(cards) == 24
    for definition_id, *_rest in NEW_CHARACTERS:
        assert sum(value['definition_id'] == definition_id for value in cards) == 2
    state = engine.new_match(catalog.starter_cards(), cards, random.Random(3))
    assert state['status'] == 'active'


@pytest.mark.django_db
def test_new_cards_use_existing_pack_weights_and_persist_as_tradeable_copies():
    player = create_player('new-collectibles', 'Castle!Forecast!78235')
    starter_ids = set(player.deck)
    services.grant_coins(player.user.username, 100, reason='New card pack test')
    slugs = [row[0] for row in NEW_CHARACTERS]

    def choose(definitions, *, weights, k):
        weighted = {value['definition_id']: weight for value, weight in zip(definitions, weights, strict=True)}
        assert weighted[slugs[0]] == 8 and weighted[slugs[1]] == 2
        assert k == 5
        return [catalog.CARD_DEFINITIONS[slug] for slug in [*slugs, *slugs, slugs[0]]]

    with patch('thenewboston.hearthfront.services.secrets.SystemRandom') as source:
        source.return_value.choices.side_effect = choose
        result = services.buy_pack(player)
    assert {value['definition_id'] for value in result['cards']} == set(slugs)
    assert all(not value['starter'] for value in result['cards'])
    assert player.cards.filter(definition_id__in=slugs).count() == 5
    assert set(player.deck) == starter_ids
    player.account.refresh_from_db()
    assert player.account.balance == 0
    public = Client().get('/api/hearthfront/catalog').json()['cards']
    assert set(slugs).issubset(value['definition_id'] for value in public)


@pytest.mark.parametrize(
    'slug,enemy_slug,damage,remaining_health',
    [
        ('wally-the-weather-watcher', 'big-doug-the-innkeeper', 3, 3),
        ('hazel-the-hedge-knight', 'priya-the-storm-shaman', 5, 2),
    ],
)
def test_new_characters_place_and_attack_with_standard_costs_elements_and_simultaneous_damage(
    slug, enemy_slug, damage, remaining_health
):
    state = battle()
    own, enemy = card(slug), card(enemy_slug)
    state['sides']['player']['hand'] = [own]
    state['sides']['opponent']['lanes'][2] = enemy
    plan = {'placements': [{'card_id': own['id'], 'lane': 2}], 'orders': {own['id']: 'attack'}}
    assert engine.validate_plan(state, 'player', plan)['energy_spent'] == own['play_cost'] + own['attack_cost']
    result = engine.resolve_round(state, plan, {'orders': {enemy['id']: 'attack'}})
    attack = next(event for event in result['log'] if event['type'] == 'attack' and event['side'] == 'player')
    assert attack['amount'] == damage and attack['element_bonus'] == 1
    assert result['sides']['player']['lanes'][2]['health'] == remaining_health
    assert result['sides']['player']['lanes'][2]['xp'] == 0
    assert not any(event['type'] == 'ability' for event in result['log'])


@pytest.mark.parametrize(
    'xp,expected_level,max_health,attack',
    [(2, 2, 5, 2), (14, 4, 6, 2), (23, 5, 6, 3), (40, 6, 7, 3), (98, 10, 9, 5), (500, 10, 9, 5)],
)
def test_new_character_uses_existing_level_thresholds_and_recovers_for_collection(
    xp, expected_level, max_health, attack
):
    state = battle()
    own = card('wally-the-weather-watcher', xp=xp, health=2)
    state['sides']['player']['lanes'][0] = own
    finished = engine.concede(state)
    survivor = engine.collection_updates(finished)['cards'][0]
    assert survivor['xp'] == xp + 1
    assert (survivor['level'], survivor['max_health'], survivor['attack']) == (expected_level, max_health, attack)
    assert survivor['health'] == max_health
