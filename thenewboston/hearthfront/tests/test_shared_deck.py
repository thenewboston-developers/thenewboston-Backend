"""One saved deck across modes, with owned-starter refills and stable battles."""

from collections import Counter
from copy import deepcopy

import pytest
from django.db import transaction
from django.test import Client

from thenewboston.hearthfront import alliance_wars as wars, alliances, catalog, engine, services
from thenewboston.hearthfront.alliance_models import AllianceMembership, WarBattle
from thenewboston.hearthfront.models import Card, Match
from thenewboston.hearthfront.tests.test_alliance_wars import declared, ready_alliance, started

pytestmark = pytest.mark.django_db


@pytest.fixture
def armies():
    first, players = ready_alliance('SharedAcorns')
    second, opponents = ready_alliance('SharedBirches')
    return first, players, second, opponents


def add_item(player, definition='healing-potion'):
    player.refresh_from_db()
    item = Card.objects.create(owner=player, definition_id=definition)
    services.save_deck(player, [str(item.pk), *player.deck[:-1]])
    return item


def battle_cards(battle, side='player'):
    return list(wars._cards({'sides': {side: battle.state['sides'][side]}}))


def test_deck_editor_works_during_battle_and_active_battle_keeps_its_starting_cards(armies):
    _, players, _, _ = armies
    player = players[0]
    original = list(player.deck)
    result = services.start_match(player)
    before = deepcopy(Match.objects.get(pk=result['id']).state)
    item = add_item(player)
    match = Match.objects.get(pk=result['id'])
    assert match.state == before
    player.refresh_from_db()
    assert str(item.pk) in player.deck
    assert str(item.pk) not in match.card_ids
    assert match.card_ids == original
    # Existing trading safeguards for real campaign cards remain in force.
    with pytest.raises(services.GameError, match='current match'):
        services.list_card(player, item.pk, 5)
    services.concede_match(player, match.id)
    player.refresh_from_db()
    assert str(item.pk) in player.deck


def test_each_new_war_battle_uses_latest_shared_deck_and_levels_even_in_existing_war(armies):
    war, first_battle, players, opponents = started(armies)
    player = players[0]
    before = deepcopy(first_battle.state)
    item = add_item(player)
    player.cards.filter(starter=True).update(xp=12)
    # Old deployments stored war-long snapshots. Existing rows can remain while
    # every subsequent battle uses the current real collection and saved deck.
    participant = war.participants.get(player=player)
    participant.deck = battle_cards(first_battle)
    participant.save(update_fields=['deck'])
    first_battle.refresh_from_db()
    assert first_battle.state == before
    wars.concede_battle(opponents[0], first_battle.id)
    result = wars.start_battle(player, war.id, opponents[1].id)
    cards = battle_cards(WarBattle.objects.get(pk=result['id']))
    assert any(card['id'].endswith(str(item.pk)) for card in cards)
    assert {card['xp'] for card in cards if card['starter']} == {12}
    assert len(cards) == 24


def test_offline_defender_with_incomplete_deck_and_active_campaign_can_be_attacked(armies):
    war, players, opponents = declared(armies)
    defender = opponents[0]
    normal = services.start_match(defender)
    before = deepcopy(Match.objects.get(pk=normal['id']).state)
    defender.deck = []
    defender.save(update_fields=['deck'])
    result = wars.start_battle(players[0], war.id, defender.id)
    defender.refresh_from_db()
    assert len(defender.deck) == 24
    assert len(defender.deck_refill['added_cards']) == 24
    assert len(battle_cards(WarBattle.objects.get(pk=result['id']), 'opponent')) == 24
    assert Match.objects.get(pk=normal['id']).state == before


def test_listing_refills_actual_deck_and_notice_survives_reads_until_manual_save(armies):
    _, players, _, _ = armies
    player = players[0]
    item = add_item(player)
    count = player.cards.count()
    services.list_card(player, item.pk, 5)
    player.refresh_from_db()
    assert str(item.pk) not in player.deck
    assert len(player.deck) == 24
    notice = player.deck_refill
    assert notice['removed_cards'] == [{'id': str(item.pk), 'name': 'Healing Potion'}]
    assert len(notice['added_cards']) == 1
    replacement = player.cards.get(pk=notice['added_cards'][0]['id'])
    assert replacement.starter and catalog.CARD_DEFINITIONS[replacement.definition_id]['type'] == 'character'
    assert player.cards.count() == count
    client = Client()
    client.force_login(player.user)
    for url in ('/api/hearthfront/deck', '/api/hearthfront/collection', '/api/hearthfront/me'):
        assert client.get(url).json()['deck_refill'] == notice
    assert (
        alliances.detail(player, AllianceMembership.objects.get(player=player).alliance_id)['alliance']['deck_refill']
        == notice
    )
    invalid = client.put('/api/hearthfront/deck', {'card_ids': []}, content_type='application/json')
    assert invalid.status_code == 400
    assert client.get('/api/hearthfront/deck').json()['deck_refill'] == notice
    saved = client.put('/api/hearthfront/deck', {'card_ids': player.deck}, content_type='application/json')
    assert saved.status_code == 200 and saved.json()['deck_refill'] is None
    assert client.get('/api/hearthfront/me').json()['deck_refill'] is None


@pytest.mark.parametrize('still_selected', [False, True])
def test_consumption_refills_latest_saved_deck_without_restoring_old_selection(armies, still_selected):
    _, players, _, _ = armies
    player = players[0]
    item = add_item(player)
    result = services.start_match(player)
    # Keep a stale match/player object as an adversarial background-worker case.
    stale = Match.objects.select_related('player').get(pk=result['id'])
    second_item = Card.objects.create(owner=player, definition_id='ward')
    player.refresh_from_db()
    updated = (
        [str(second_item.pk), *player.deck[1:]] if not still_selected else [*player.deck[:-1], str(second_item.pk)]
    )
    services.save_deck(player, updated)
    board = stale.state['sides']['player']
    for zone in ('hand', 'deck'):
        consumed = next((card for card in board[zone] if card['id'] == str(item.pk)), None)
        if consumed:
            board[zone].remove(consumed)
            board['spent'].append(consumed)
            break
    stale.state = engine.concede(stale.state)
    services.apply_match_updates(stale)
    player.refresh_from_db()
    assert str(second_item.pk) in player.deck
    assert str(item.pk) not in player.deck
    assert len(player.deck) == 24
    if not still_selected:
        assert player.deck == updated and player.deck_refill == {}
    else:
        assert player.deck_refill['removed_cards'] == [{'id': str(item.pk), 'name': 'Healing Potion'}]
    assert Card.objects.get(pk=item.pk).destroyed_at is not None


def test_refill_obeys_copy_limit_ownership_listing_and_edition_rules(armies):
    _, players, _, _ = armies
    player, other = players
    gary = Card.objects.create(owner=player, definition_id='gary-the-gnome')
    unavailable = Card.objects.create(owner=player, definition_id='ward')
    services.list_card(player, unavailable.pk, 5)
    locked_definition = next(d for d in catalog.CARD_DEFINITIONS if catalog.edition_id(d) == 'oddwick')
    locked = Card.objects.create(owner=player, definition_id=locked_definition)
    original_cards = player.cards.count()
    player.deck = [str(gary.pk), *player.deck, str(unavailable.pk), str(locked.pk), other.deck[0], 'invalid']
    player.save(update_fields=['deck'])
    result = services.deck_json(player)
    with transaction.atomic():
        cards = services.validate_deck(player, result['card_ids'])
    assert max(Counter(card.definition_id for card in cards).values()) == 2
    assert str(gary.pk) in result['card_ids']
    assert {str(unavailable.pk), str(locked.pk), other.deck[0]}.isdisjoint(result['card_ids'])
    assert player.cards.count() == original_cards


def test_legacy_sync_endpoint_is_harmless_during_war(armies):
    war, players, _ = declared(armies)
    item = add_item(players[0])
    detail = alliances.update_war_deck(players[0], war.attacker_id)['alliance']
    assert detail['current_deck_size'] == 24
    assert str(item.pk) in {card['id'] for card in detail['saved_war_deck']}
    assert AllianceMembership.objects.get(player=players[0]).war_deck != detail['saved_war_deck']
