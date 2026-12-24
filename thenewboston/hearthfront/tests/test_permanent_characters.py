"""Character ownership is independent from the temporary battlefield."""

from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.hearthfront import engine, services
from thenewboston.hearthfront.models import Card, Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


def test_legacy_zero_health_characters_are_playable_and_listings_are_full_health():
    player = create_player('permanent-owner', 'Fort!Permanent!123')
    player.cards.update(health=0, xp=15)
    services.save_deck(player, player.deck)
    result = services.start_match(player)
    match = Match.objects.get(pk=result['id'])
    characters = engine.collection_updates(match.state)['cards']
    assert all(card['health'] == card['max_health'] and card['level'] == 4 for card in characters)
    assert match.state['_balance_snapshot']['rules']['permanent_characters'] is True
    services.concede_match(player, match.id)
    damaged = Card.objects.create(owner=player, definition_id='gary-the-gnome', health=0, xp=15)
    listing = services.list_card(player, str(damaged.id), 10)
    assert listing['card']['health'] == listing['card']['max_health'] == 5


def test_resuming_a_predeployment_match_recovers_only_its_characters():
    player = create_player('old-active', 'Fort!Permanent!456')
    old_loss = Card.objects.create(
        owner=player, definition_id='gary-the-gnome', health=0, xp=3, destroyed_at=timezone.now()
    )
    current_loss = Card.objects.create(owner=player, definition_id='steve-the-goose', health=1, xp=8)
    starter = player.cards.filter(starter=True, definition_id='steve-the-goose').first()
    player.deck = [str(current_loss.id) if value == str(starter.id) else value for value in player.deck]
    player.save(update_fields=['deck'])
    result = services.start_match(player)
    match = Match.objects.get(pk=result['id'])
    board = match.state['sides']['player']
    fallen = services.card_json(current_loss)
    fallen['health'] = 0
    for zone in ('hand', 'deck'):
        board[zone] = [card for card in board[zone] if card['id'] != str(current_loss.id)]
    board['fallen'] = [fallen]
    match.state['destroyed_ids'] = [str(current_loss.id)]
    match.deadline = timezone.now() + timedelta(minutes=3)
    match.save()
    Card.objects.filter(pk=current_loss.id).update(health=0, destroyed_at=timezone.now())

    outcome = services.concede_match(player, match.id)

    current_loss.refresh_from_db()
    old_loss.refresh_from_db()
    player.refresh_from_db()
    assert current_loss.destroyed_at is None and current_loss.health == 2
    assert (current_loss.xp, current_loss.matches, current_loss.wins) == (8, 1, 0)
    assert str(current_loss.id) in player.deck
    assert old_loss.destroyed_at is not None and old_loss.health == 0
    assert outcome['sides']['player']['fallen'][0]['health'] == 0
    next_match = services.start_match(player)
    next_cards = engine.collection_updates(Match.objects.get(pk=next_match['id']).state)['cards']
    replayed = next(card for card in next_cards if card['id'] == str(current_loss.id))
    assert replayed['health'] == replayed['max_health'] == 2
