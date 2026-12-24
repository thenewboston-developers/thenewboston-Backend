"""Hearthfront participates in discovery without exposing private battle state."""

from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from thenewboston.hearthfront.models import Match, Player
from thenewboston.hearthfront.services import ensure_player

pytestmark = pytest.mark.django_db


def read(user=None):
    client = APIClient()
    if user:
        client.force_authenticate(user)
    return client.get('/api/games/hub').data


def test_hub_counts_hearthfront_plays_and_resumes_only_the_current_members_battle(bucky, dmitry):
    cache.clear()
    player = ensure_player(bucky)
    other_player = ensure_player(dmitry)
    active = Match.objects.create(
        player=player,
        state={'private_hand': 'never-in-the-hub'},
        ai_plan={'private_plan': 'never-in-the-hub'},
        deadline=timezone.now() + timedelta(minutes=3),
    )
    Match.objects.create(player=other_player, state={}, deadline=timezone.now() + timedelta(minutes=3))
    old = Match.objects.create(player=player, state={}, status='finished', deadline=timezone.now())
    Match.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=8))

    data = read(bucky)
    assert data['plays']['hearthfront'] == {'total': 3, 'week': 2}
    assert data['your_matches'] == [
        {
            'game': 'hearthfront',
            'id': str(active.pk),
            'mode': 'computer',
            'needs_response': False,
            'opponent': None,
            'started_at': active.created_at,
            'status': 'active',
            'your_turn': True,
        }
    ]
    assert 'never-in-the-hub' not in str(data)
    assert read()['your_matches'] == []
    assert len(read(dmitry)['your_matches']) == 1
    cache.clear()


def test_browsing_the_games_hub_does_not_create_a_game_account(bucky):
    cache.clear()
    assert not Player.objects.filter(user=bucky).exists()
    assert read(bucky)['your_matches'] == []
    assert not Player.objects.filter(user=bucky).exists()
    cache.clear()
