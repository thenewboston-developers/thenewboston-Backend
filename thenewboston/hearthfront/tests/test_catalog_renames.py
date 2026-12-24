"""Display replacements preserve owned copies and historical combat rules."""

from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle

RENAMES = [
    ('frank-the-dwarf', 'Frank the Dwarf', 'Frank the Tank', 'fire', 'common', 3, 1, 3, 5),
    ('marcus-the-tidecaller', 'Marcus the Tidecaller', 'Nico the Reefrunner', 'water', 'uncommon', 3, 2, 4, 4),
    (
        'howard-the-tax-collector',
        'Howard the Tax Collector',
        'Terence the Mindweaver',
        'lightning',
        'rare',
        4,
        2,
        6,
        4,
    ),
]


@pytest.mark.parametrize('slug,old_name,new_name,element,rarity,play,cost,attack,health', RENAMES)
def test_renamed_catalog_preserves_definition_balance_and_starter_membership(
    slug, old_name, new_name, element, rarity, play, cost, attack, health
):
    definition = catalog.CARD_DEFINITIONS[slug]
    assert definition['name'] == new_name
    assert (
        definition['element'],
        definition['rarity'],
        definition['play_cost'],
        definition['attack_cost'],
        definition['base_attack'],
        definition['base_health'],
    ) == (element, rarity, play, cost, attack, health)
    assert slug in catalog.STARTER_IDS
    public = next(card for card in catalog.serialize_catalog() if card['definition_id'] == slug)
    assert public['name'] == new_name and old_name not in public.values()


def test_legacy_snapshot_names_and_log_text_update_without_mutating_saved_data():
    original = {
        'cards': [
            {'definition_id': slug, 'name': old, 'description': 'Old flavor text', 'id': f'copy-{index}', 'health': 2}
            for index, (slug, old, *_rest) in enumerate(RENAMES)
        ],
        'log': [
            {
                'card_name': 'Howard the Tax Collector',
                'target_name': 'Marcus the Tidecaller',
                'message': 'Howard the Tax Collector attacks Marcus the Tidecaller. Big Doug the Innkeeper rests.',
                'card_id': 'unchanged-copy',
                'damage': 6,
            }
        ],
    }
    saved = deepcopy(original)
    result = catalog.normalize_display_names(original)
    assert original == saved
    assert result['log'][0] == {
        'card_name': 'Terence the Mindweaver',
        'target_name': 'Nico the Reefrunner',
        'message': 'Terence the Mindweaver attacks Nico the Reefrunner. Rufus the Doofus rests.',
        'card_id': 'unchanged-copy',
        'damage': 6,
    }
    for index, (slug, _old, new, *_rest) in enumerate(RENAMES):
        assert result['cards'][index] == {
            'definition_id': slug,
            'name': new,
            'description': catalog.CARD_DEFINITIONS[slug]['description'],
            'id': f'copy-{index}',
            'health': 2,
        }


@pytest.mark.django_db
@pytest.mark.parametrize('status', ['active', 'finished'])
def test_collection_match_and_replay_rename_preserve_copy_progress_and_account(status):
    player = create_player('renamed-cards', 'Unchanged!Collection!9347')
    services.grant_coins(player.user.username, 75, reason='Existing balance')
    owned = player.cards.filter(definition_id__in=[row[0] for row in RENAMES]).order_by('id')
    original_cards = list(owned.values())
    original_deck = list(player.deck)
    state = battle()
    for lane, (slug, old_name, _new_name, *_rest) in enumerate(RENAMES):
        copy = owned.filter(definition_id=slug).first()
        copy.health, copy.xp, copy.matches, copy.wins = 2, 15, 12, 7
        copy.save(update_fields=['health', 'xp', 'matches', 'wins'])
        card = services.card_json(copy)
        card['name'] = old_name
        card['health'] = 2  # Damage belongs to the saved battlefield, not the collection.
        state['sides']['player']['lanes'][lane] = card
    if status == 'finished':
        state['status'], state['winner'] = 'finished', 'player'
    state['log'] = [{'type': 'rest', 'round': 1, 'message': 'Marcus the Tidecaller rests.'}]
    state['_replay'] = {
        'round': 1,
        'cards': {card['id']: card for card in state['sides']['player']['lanes'] if card},
        'events': state['log'],
    }
    match = Match.objects.create(
        player=player, status=status, state=state, deadline=timezone.now() + timedelta(minutes=3)
    )
    stored_state = deepcopy(state)
    data = services.match_json(match)
    assert match.state == stored_state
    for lane, (slug, _old, new_name, *_rest) in enumerate(RENAMES):
        card = data['sides']['player']['lanes'][lane]
        assert card['definition_id'] == slug and card['name'] == new_name
        assert card['health'] == 2 and card['xp'] == 15 and card['level'] == 4
        assert card['battles'] == 12 and card['wins'] == 7 and card['starter'] is True
        assert data['replay']['cards'][card['id']]['name'] == new_name
        assert services.card_json(owned.get(pk=card['id']))['name'] == new_name
    assert data['log'][0]['message'] == 'Nico the Reefrunner rests.'
    assert data['replay']['events'][0]['message'] == 'Nico the Reefrunner rests.'
    player.refresh_from_db()
    player.account.refresh_from_db()
    match.refresh_from_db()
    assert player.deck == original_deck and player.account.balance == 75
    assert match.state == stored_state
    assert set(owned.values_list('id', flat=True)) == {card['id'] for card in original_cards}
    if status == 'active':
        assert engine.validate_plan(state, 'player', {'orders': {}})['energy_spent'] == 0
