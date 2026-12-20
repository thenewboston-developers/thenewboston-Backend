"""Play through the public API with independent clients so no player's view can stand in for another's."""

from datetime import timedelta
from random import Random
from uuid import uuid4

import pytest
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.notifications.models import Notification
from thenewboston.texas_holdem import engine

BASE = '/api/texas-holdem/tables'
pytestmark = pytest.mark.django_db


def member(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def guest():
    client = APIClient()
    session = client.post('/api/guest-games/session', {})
    client.credentials(HTTP_X_GUEST_TOKEN=session.data['token'])
    return client


def create(client, mode='private', status=201, **fields):
    result = client.post(BASE, {'request_id': str(uuid4()), 'mode': mode, **fields})
    assert result.status_code == status, result.data
    return result.json()


def read(client, table, status=200):
    result = client.get(f'{BASE}/{table["id"]}')
    assert result.status_code == status, result.data
    if status == 200:
        assert result['Cache-Control'] == 'private, no-store'
    return result.json()


def act(client, table, action, status=200, **fields):
    payload = {'action': action, 'expected_version': table['version'], **fields}
    result = client.post(f'{BASE}/{table["id"]}/actions', payload)
    assert result.status_code == status, result.data
    return result.json() if status != 204 else None


@pytest.fixture
def heads_up(bucky, dmitry):
    host, opponent = member(bucky), member(dmitry)
    room = act(host, create(host), 'invite', user_id=dmitry.pk)
    joined = act(opponent, room, 'join')
    return host, opponent, act(host, joined, 'deal')


def test_private_tables_require_an_invite_even_with_the_url(bucky, dmitry):
    host, friend, stranger = member(bucky), member(dmitry), member(baker.make('users.User'))
    table = create(host)
    assert table['is_host'] and not table['can_deal']
    act(host, table, 'invite', 400, user_id=bucky.pk)
    invited = act(host, table, 'invite', user_id=dmitry.pk)
    act(host, table, 'invite', 409, user_id=dmitry.pk)
    notice = Notification.objects.get(owner=dmitry).payload
    assert notice['notification_type'] == 'TEXAS_HOLDEM_INVITE'
    assert notice['table_id'] == table['id']
    assert notice['challenger']['id'] == bucky.pk
    assert stranger.get(BASE).json() == {'mine': [], 'open': []}
    read(stranger, invited, 404)
    act(stranger, invited, 'join', 404)
    assert friend.get(BASE).json()['mine'][0]['invited']
    pending = read(friend, invited)
    assert pending['invited'] and pending['viewer'] is None
    joined = act(friend, pending, 'join')
    assert joined['viewer'] == 1 and not joined['invited']
    act(friend, joined, 'invite', 403, user_id=baker.make('users.User').pk)
    act(friend, joined, 'deal', 400)
    assert read(host, joined)['can_deal']


@pytest.mark.parametrize('action', ['decline', 'revoke'])
def test_removing_an_invitation_withdraws_access(bucky, dmitry, action):
    host, friend = member(bucky), member(dmitry)
    invited = act(host, create(host), 'invite', user_id=dmitry.pk)
    if action == 'decline':
        act(friend, invited, action, 204)
    else:
        act(host, invited, action, user_id=dmitry.pk)
    read(friend, invited, 404)
    assert not friend.get(BASE).json()['mine']
    assert not read(host, invited)['invitations']


def test_open_tables_allow_joining_before_the_deal_and_transfer_host(bucky, dmitry):
    host, friend, third = member(bucky), member(dmitry), member(baker.make('users.User'))
    table = create(host, 'public')
    assert friend.get(BASE).json()['open'][0]['id'] == table['id']
    joined = act(friend, table, 'join')
    act(third, table, 'join', 409)
    joined = act(third, joined, 'join')
    act(host, joined, 'leave', 204)
    room = read(friend, joined)
    assert room['is_host'] and room['count'] == 2
    playing = act(friend, room, 'deal')
    assert not host.get(BASE).json()['open']
    act(host, playing, 'join', 400)
    act(friend, playing, 'leave', 204)
    assert read(third, playing)['is_host']


def test_hole_cards_are_private_until_showdown_and_checks_are_versioned(heads_up):
    host, friend, table = heads_up
    other = read(friend, table)
    assert table['hand']['legal']['call'] == 5
    assert other['hand']['legal'] is None
    for viewer, view in enumerate([table, other]):
        hand = view['hand']
        assert 'deck' not in hand and 'acted_at' not in hand['seats'][viewer]
        assert len(hand['seats'][viewer]['cards']) == 2
        assert not hand['seats'][1 - viewer]['cards']
        assert hand['seats'][viewer]['hand']['cards'] == hand['seats'][viewer]['cards']
        assert hand['seats'][1 - viewer]['hand'] is None
        assert [entry['action'] for entry in hand['log']] == ['small_blind', 'big_blind']
        assert [seat['start'] for seat in hand['seats']] == [1000, 1000]
        assert view['turn_seconds'] == 60
    listed = host.get(BASE).json()['mine'][0]
    assert 'hand' not in listed
    assert (listed['stack'], listed['hand_number']) == (995, 1)
    act(friend, other, 'check', 400)
    act(host, table, 'check', 400)
    for amount in (19, 1001, 22.5, None):
        act(host, table, 'raise', 400, amount=amount)
    assert read(host, table) == table
    raised = act(host, table, 'raise', amount=25)
    act(host, table, 'raise', 409, amount=25)
    flop = act(friend, raised, 'call')
    assert flop['hand']['pot'] == 50
    assert len(flop['hand']['board']) == 3
    room = flop
    for _ in range(3):
        room = act(friend, room, 'check')
        room = act(host, room, 'check')
    assert room['status'] == 'complete'
    assert len(room['hand']['board']) == 5
    assert all(len(seat['cards']) == 2 for seat in room['hand']['seats'])
    assert all(len(seat['hand']['cards']) == 5 and seat['hand']['name'] for seat in room['hand']['seats'])
    assert [entry['street'] for entry in room['hand']['log'] if 'street' in entry] == ['flop', 'turn', 'river']
    assert sum(seat['stack'] for seat in room['hand']['seats']) == 2000
    assert sum(winner['amount'] for winner in room['hand']['winners']) == 50
    second = act(friend, room, 'deal')
    assert second['hand_number'] == 2 and second['hand']['dealer'] == 1
    assert not second['hand']['seats'][0]['cards']


def test_seated_players_see_each_other_with_the_small_avatar_once_it_is_made(bucky, dmitry, heads_up):
    host, friend, table = heads_up
    assert [player['avatar'] for player in table['players']] == [None, None]
    bucky.avatar = 'images/bucky.png'
    bucky.save()
    assert read(friend, table)['players'][0]['avatar'].endswith('images/bucky.png')
    bucky.avatar_thumbnail = 'thumbnails/bucky.webp'
    bucky.avatar_thumbnail_source = 'images/older.png'
    bucky.save()
    assert read(friend, table)['players'][0]['avatar'].endswith('images/bucky.png')
    bucky.avatar_thumbnail_source = 'images/bucky.png'
    bucky.save()
    assert read(friend, table)['players'][0]['avatar'].endswith('thumbnails/bucky.webp')
    assert friend.get(BASE).json()['mine'][0]['host']['avatar'].endswith('thumbnails/bucky.webp')


def test_timeout_checks_when_free_and_folds_facing_a_bet(heads_up):
    host, friend, room = heads_up
    called = act(host, room, 'call')
    with freeze_time(called['deadline']) as clock:
        clock.tick(timedelta(seconds=1))
        flop = read(friend, room)
        assert flop['hand']['street'] == 'flop'
        assert read(host, room)['version'] == flop['version']
        checked = act(friend, flop, 'check')
        raised = act(host, checked, 'raise', amount=20)
        clock.tick(timedelta(seconds=61))
        # A late response cannot undo the automatic fold, even if it arrives before the next poll.
        act(friend, raised, 'call', 409)
        finished = read(host, raised)
        assert finished['status'] == 'complete'
        assert finished['hand']['winners'][0]['seat'] == 0
        assert finished['hand']['seats'][1]['folded']
        assert not finished['hand']['seats'][1]['cards']
        assert not read(friend, room)['hand']['seats'][0]['cards']


def test_computer_play_is_private_and_repeat_creation_is_idempotent(bucky):
    player, stranger = guest(), guest()
    request_id = str(uuid4())
    create(APIClient(), 'computer', 401)
    create(player, 'private', 403)
    create(player, 'public', 403)
    create(player, 'computer', 400, opponents=6)
    table = create(player, 'computer', request_id=request_id)
    assert create(player, 'computer', request_id=request_id) == table
    assert table['viewer'] == 0 and table['deadline'] is None
    assert len(table['players']) == 2
    assert not table['hand']['seats'][1]['cards']
    read(stranger, table, 404)
    read(member(bucky), table, 404)
    act(stranger, table, 'fold', 404)
    finished = act(player, table, 'fold')
    assert finished['status'] == 'complete'
    following = act(player, finished, 'deal')
    assert following['hand_number'] == 2
    assert following['status'] == 'complete' or following['hand']['turn'] == 0
    act(player, following, 'leave', 204)
    assert not player.get(BASE).json()['mine']
    read(player, following, 404)


def test_six_player_computer_table_returns_control_or_settles(bucky):
    client = member(bucky)
    room = create(client, 'computer', opponents=5)
    assert len(room['players']) == 6
    if room['status'] == 'playing':
        assert room['your_turn'] and room['hand']['legal']
        room = act(client, room, 'fold')
    assert room['status'] == 'complete'
    assert sum(seat['stack'] for seat in room['hand']['seats']) == 6000


def test_replacing_the_only_player_with_chips_restarts_without_revealing_their_cards(bucky, dmitry, monkeypatch):
    # A non-split showdown. The incoming player replaces the winner in seat zero.
    monkeypatch.setattr(engine, 'RANDOM', Random(18))
    host, friend, third = member(bucky), member(dmitry), member(baker.make('users.User'))
    joined = act(friend, create(host, 'public'), 'join')
    room = act(host, joined, 'deal')
    raised = act(host, room, 'raise', amount=1000)
    settled = act(friend, raised, 'call')
    assert settled['hand']['seats'][0]['stack'] == 2000
    act(host, settled, 'leave', 204)
    replaced = act(third, read(friend, settled), 'join')
    assert replaced['viewer'] == 0 and replaced['hand'] is None
    restarted = act(friend, replaced, 'deal')
    assert restarted['status'] == 'playing'
    assert restarted['hand_number'] == 2
    assert not restarted['hand']['seats'][0]['cards']


def test_games_hub_lists_private_invitations_and_turns_only_for_participants(bucky, dmitry):
    host, friend, outsider = member(bucky), member(dmitry), member(baker.make('users.User'))
    invited = act(host, create(host), 'invite', user_id=dmitry.pk)

    def matches(client):
        return [row for row in client.get('/api/games/hub').json()['your_matches'] if row['game'] == 'texas_holdem']

    assert not matches(outsider)
    [invite] = matches(friend)
    assert invite['id'] == invited['id'] and invite['needs_response']
    assert invite['opponent']['id'] == bucky.pk
    joined = act(friend, invited, 'join')
    act(host, joined, 'deal')
    [mine] = matches(host)
    [theirs] = matches(friend)
    assert mine['your_turn'] and not theirs['your_turn']
    assert not theirs['needs_response'] and 'hand' not in mine


def test_public_invites_reserve_a_seat_and_do_not_show_cards_to_onlookers(bucky, dmitry):
    host, invited, other = member(bucky), member(dmitry), member(baker.make('users.User'))
    room = act(host, create(host, 'public'), 'invite', user_id=dmitry.pk)
    for _ in range(4):
        room = act(member(baker.make('users.User')), room, 'join')
    act(other, room, 'join', 400)
    joined = act(invited, room, 'join')
    assert joined['count'] == 6
    act(other, joined, 'join', 400)
    dealt = act(host, joined, 'deal')
    onlooker = read(other, dealt)
    assert onlooker['hand'] is None and not onlooker['players']
    act(other, dealt, 'fold', 403)


def test_background_sweep_expires_a_disconnected_turn_only_once(heads_up):
    from thenewboston.texas_holdem.tasks import sweep_poker_turns

    host, _, table = heads_up
    with freeze_time(table['deadline']):
        sweep_poker_turns()
        sweep_poker_turns()
        # Go through the lobby, which never advances a deadline on read.
        assert host.get(BASE).json()['mine'][0]['status'] == 'complete'
        assert read(host, table)['version'] == table['version'] + 1
