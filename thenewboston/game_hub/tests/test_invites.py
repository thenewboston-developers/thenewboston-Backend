"""A game link can be shared publicly, but starts at most one free match between members."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from django.core.cache import cache
from django.db import connections
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.chess.models import ChessMatch
from thenewboston.game_hub.models import GameInvite
from thenewboston.game_hub.tasks import delete_expired_game_invites
from thenewboston.notifications.models import Notification
from thenewboston.users.gaming import BOARD_GAMES

pytestmark = pytest.mark.django_db
URL = '/api/games/invites'


@pytest.fixture(autouse=True)
def reset_throttles():
    cache.clear()
    yield
    cache.clear()


def client(member=None):
    api = APIClient()
    if member:
        api.force_authenticate(member)
    return api


def create(host, game='chess'):
    response = client(host).post(URL, {'game': game})
    assert response.status_code == 201, response.data
    return f'{URL}/{response.data["token"]}'


@pytest.mark.parametrize('game', BOARD_GAMES, ids=lambda game: game.key)
def test_invite_starts_one_normal_free_match_and_notifies_only_host(game, bucky, dmitry, tnb_currency):
    host, friend = client(bucky), client(dmitry)
    created = host.post(URL, {'game': game.key, 'stake_amount': 100, 'max_spend_amount': 100, 'time_limit_seconds': 10})
    assert created.status_code == 201, created.data
    data = created.json()
    assert data['is_host'] and data['status'] == 'pending'
    assert UUID(data['token']).version == 4
    assert data['game'] == game.key and data['time_limit_seconds'] == 900
    assert data['rated'] == (game.key in {'chess', 'connect_five'})
    link = f'{URL}/{data["token"]}'
    assert host.get(link).json() == data
    assert not game.model.objects.exists()

    response = friend.post(f'{link}/accept', {'stake_amount': 100})
    assert response.status_code == 200, response.data
    result = response.json()
    match = game.model.objects.get()
    assert result['status'] == 'accepted' and result['match_id'] == match.pk
    assert not result['is_host']
    assert match.mode == 'human' and match.status == 'active'
    assert match.time_limit_seconds == 900 and match.prize_pool_total == 0
    assert getattr(match, game.first) == bucky and getattr(match, game.second) == dmitry
    if game.key == 'connect_five':
        assert match.challenge.stake_amount == match.max_spend_amount == 0
    else:
        assert match.stake_amount == 0

    assert host.get(link).data['match_id'] == match.pk
    assert friend.post(f'{link}/accept').json() == result
    assert game.model.objects.count() == 1
    notification = Notification.objects.get()
    assert notification.owner == bucky
    assert notification.payload == {
        'notification_type': 'GAME_INVITE_ACCEPTED',
        'game': game.key,
        'match_id': match.pk,
        'opponent': {'id': dmitry.id, 'username': dmitry.username, 'avatar': None},
    }


def test_preview_is_read_only_and_private_data_is_not_disclosed(bucky, dmitry):
    visitor, host, friend = client(), client(bucky), client(dmitry)
    assert visitor.post(URL, {'game': 'chess'}).status_code == 401
    assert host.post(URL, {'game': 'slots'}).status_code == 400
    assert visitor.get(f'{URL}/{uuid4()}').status_code == 404
    link = create(bucky)
    preview = visitor.get(link)
    assert preview['Cache-Control'] == 'private, no-store'
    assert preview.data['host'] == {'id': bucky.pk, 'username': 'bucky', 'avatar': None}
    assert preview.data['match_id'] is None and not preview.data['is_host']
    assert visitor.post(f'{link}/accept').status_code == visitor.post(f'{link}/cancel').status_code == 401
    assert host.post(f'{link}/accept').status_code == friend.post(f'{link}/cancel').status_code == 403
    assert not ChessMatch.objects.exists()
    assert friend.post(f'{link}/accept').status_code == 200
    outsider = client(baker.make('users.User'))
    assert outsider.post(f'{link}/accept').status_code == host.post(f'{link}/cancel').status_code == 409
    for viewer in (visitor, outsider):
        assert viewer.get(link).data == {**preview.data, 'status': 'accepted'}


def test_expired_cancelled_and_inactive_hosts_cannot_start_games(bucky, dmitry):
    host, friend = client(bucky), client(dmitry)
    expired = create(bucky)
    GameInvite.objects.update(expires_at=timezone.now())
    assert friend.get(expired).data['status'] == 'expired'
    assert friend.post(f'{expired}/accept').status_code == 409
    cancelled = create(bucky)
    assert host.post(f'{cancelled}/cancel').data['status'] == 'cancelled'
    assert host.post(f'{cancelled}/cancel').status_code == 200
    assert friend.get(cancelled).data['status'] == 'cancelled'
    assert friend.post(f'{cancelled}/accept').status_code == 409
    inactive = create(bucky)
    bucky.is_active = False
    bucky.save()
    assert friend.get(inactive).status_code == friend.post(f'{inactive}/accept').status_code == 404
    assert not ChessMatch.objects.exists()


def test_open_link_cap_and_cleanup_leave_existing_games_intact(bucky, dmitry):
    links = [create(bucky) for _ in range(10)]
    host = client(bucky)
    assert host.post(URL, {'game': 'chess'}).status_code == 409
    assert client(dmitry).post(f'{links[0]}/accept').status_code == 200
    GameInvite.objects.filter(match_id__isnull=False).update(expires_at=timezone.now() - timedelta(days=2))
    fresh = create(bucky)
    delete_expired_game_invites()
    assert host.get(links[0]).status_code == 404
    assert host.get(fresh).status_code == 200
    assert ChessMatch.objects.get().status == 'active'


def test_failed_game_creation_preserves_link_and_normal_match_limits(bucky, dmitry):
    link = create(bucky)
    existing = [
        ChessMatch.objects.create(host=bucky, guest=dmitry, host_side='white', status='active', mode='human')
        for _ in range(10)
    ]
    assert client(dmitry).post(f'{link}/accept').status_code == 400
    assert GameInvite.objects.get().status == 'pending'
    assert not Notification.objects.exists()
    existing[0].delete()
    assert client(dmitry).post(f'{link}/accept').status_code == 200


@pytest.mark.django_db(transaction=True)
def test_simultaneous_claims_only_start_one_match(bucky, dmitry, monkeypatch):
    monkeypatch.setattr(Notification, 'stream', lambda self: None)
    link = create(bucky)
    barrier = Barrier(2)

    def accept(friend):
        try:
            barrier.wait(timeout=10)
            return client(friend).post(f'{link}/accept').status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(accept, [dmitry, baker.make('users.User')], timeout=20)) == [200, 409]
    invite = GameInvite.objects.get()
    assert invite.match_id == ChessMatch.objects.get().pk
    assert invite.accepted_by_id == ChessMatch.objects.get().guest_id
    assert Notification.objects.count() == 1
