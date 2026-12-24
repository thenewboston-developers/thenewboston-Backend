"""Regression coverage from the independent economy and match review."""

from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.hearthfront import catalog, services
from thenewboston.hearthfront.models import Card, Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


def test_concede_resolves_already_expired_round_before_preserving_survivors():
    player = create_player('deadline-review', 'Fort!Deadline!7731')
    mortal = Card.objects.create(owner=player, definition_id='steve-the-goose', health=1)
    starter = player.cards.filter(definition_id='steve-the-goose', starter=True).first()
    player.deck = [str(mortal.id) if value == str(starter.id) else value for value in player.deck]
    player.save(update_fields=['deck'])
    payload = services.start_match(player)
    match = Match.objects.get(pk=payload['id'])
    match.state['round'] = 8
    match.state['energy'] = 8
    board = match.state['sides']['player']
    for zone in ('hand', 'deck'):
        board[zone] = [card for card in board[zone] if card['id'] != str(mortal.id)]
    board['lanes'][0] = services.card_json(mortal)
    opponent = catalog.make_card('frank-the-dwarf', card_id='review-opponent')
    match.state['sides']['opponent']['lanes'][0] = opponent
    match.ai_plan = {'orders': {opponent['id']: 'attack'}}
    match.deadline = timezone.now() - timedelta(seconds=1)
    match.save()

    result = services.concede_match(player, match.id)

    mortal.refresh_from_db()
    assert mortal.destroyed_at is None
    assert mortal.health == services.card_json(mortal)['max_health']
    assert result['status'] == 'finished'
    assert any(event['type'] == 'death' and event['card_id'] == str(mortal.id) for event in result['log'])
