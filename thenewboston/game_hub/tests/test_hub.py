"""What the Games page reads: play counts, reward earners, and the visitor's own open matches."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.backgammon.models import BackgammonMatch
from thenewboston.battleship.models import BattleshipMatch
from thenewboston.casino.models import CasinoBet, CasinoCommitment, CasinoFund
from thenewboston.checkers.models import CheckersMatch
from thenewboston.chess.models import ChessMatch
from thenewboston.connect_five.models import ConnectFiveChallenge, ConnectFiveMatch
from thenewboston.dots_and_boxes.models import DotsAndBoxesMatch
from thenewboston.game_hub import hub
from thenewboston.game_rewards.models import GameRewardDecision
from thenewboston.game_rewards.services import contribute, settle_computer_reward
from thenewboston.hex.models import HexMatch
from thenewboston.mancala.models import MancalaMatch
from thenewboston.reversi.models import ReversiMatch
from thenewboston.texas_holdem.models import PokerMember, PokerTable
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db

URL = '/api/games/hub'
BOARD_GAMES = {
    'backgammon',
    'battleship',
    'checkers',
    'chess',
    'connect_five',
    'dots_and_boxes',
    'hex',
    'mancala',
    'reversi',
}


@pytest.fixture(autouse=True)
def fresh_summary():
    cache.clear()
    yield
    cache.clear()


def statements(queries):
    """What a request asked the database, without the savepoint every request opens and closes."""
    return [query['sql'] for query in queries if 'SAVEPOINT' not in query['sql']]


def read(user=None, client=None):
    client = client or APIClient()
    if user:
        client.force_authenticate(user)
    response = client.get(URL)
    assert response.status_code == 200, response.data
    return response.data


def match(model, sides, creator, opponent=None, *, status='active', **fields):
    """A match between the member who made it and the member they invited, or the computer when nobody was."""
    first, second = sides
    return model.objects.create(
        **{first: creator, second: opponent}, mode='human' if opponent else 'computer', status=status, **fields
    )


def challenge(challenger, opponent, currency, *, status='pending', minutes=5):
    return ConnectFiveChallenge.objects.create(
        challenger=challenger,
        opponent=opponent,
        currency=currency,
        stake_amount=0,
        max_spend_amount=0,
        time_limit_seconds=300,
        status=status,
        expires_at=timezone.now() + timedelta(minutes=minutes),
    )


def connect_five(player, opponent=None, *, active_player=None, currency=None, status='active'):
    fields = {'clock_a_remaining_ms': 1, 'clock_b_remaining_ms': 1, 'max_spend_amount': 0, 'time_limit_seconds': 300}
    if opponent:
        fields['challenge'] = challenge(player, opponent, currency, status='accepted')
    else:
        fields['request_id'] = uuid4()
    return ConnectFiveMatch.objects.create(
        player_a=player,
        player_b=opponent,
        mode='human' if opponent else 'computer',
        status=status,
        active_player=active_player,
        **fields,
    )


def casino_bet(user, wallet, game, *, status='settled'):
    now = timezone.now()
    fund, _ = CasinoFund.objects.get_or_create(pk=1)
    return CasinoBet.objects.create(
        fund=fund,
        user=user,
        wallet=wallet,
        request_id=uuid4(),
        request_fingerprint='f',
        game=game,
        rules_version=1,
        amount=25,
        total_stake=25,
        house_exposure=100,
        status=status,
        payout=50 if status == 'settled' else 0,
        settlement_reason='resolved' if status == 'settled' else '',
        settled_at=now if status == 'settled' else None,
        commitment=CasinoCommitment.objects.create(
            user=user, server_seed_hash='h', encrypted_server_seed='e', expires_at=now
        ),
        client_seed='c',
        revealed_server_seed='s' if status == 'settled' else '',
    )


def entry(data, game, match_id):
    return next(row for row in data['your_matches'] if row['game'] == game and row['id'] == match_id)


def test_an_empty_site_answers_anyone_and_cannot_be_written_to():
    client = APIClient()
    response = client.get(URL)
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, no-store'
    assert response.data == {
        'latest_wins': [],
        'open_casino_game': None,
        'plays': {game: {'total': 0, 'week': 0} for game in BOARD_GAMES | {'cometline', 'hearthfront', 'startrail'}},
        'top_earners': [],
        'your_matches': [],
    }
    assert client.post(URL, {}).status_code == 405


def test_plays_count_every_match_that_reached_the_board(bucky, dmitry, bucky_tnb_wallet):
    hex_sides = ('red', 'blue')
    match(HexMatch, hex_sides, bucky, dmitry)
    match(HexMatch, hex_sides, bucky, status='finished')
    old = match(HexMatch, hex_sides, dmitry, bucky, status='finished')
    HexMatch.objects.filter(pk=old.pk).update(created_date=timezone.now() - timedelta(days=8))
    # An invitation nobody took up was never played
    for status in ('pending', 'cancelled', 'declined', 'expired'):
        match(HexMatch, hex_sides, bucky, dmitry, status=status)
    match(BackgammonMatch, ('white', 'black'), bucky, dmitry, status='between_games')
    # A signed-out visitor's game is a play like any other
    CheckersMatch.objects.create(guest_session=baker.make('general.GuestGameSession'), mode='computer', status='active')
    connect_five(bucky)
    connect_five(bucky, status='finished_resign')
    connect_five(bucky, status='cancelled')
    casino_bet(bucky, bucky_tnb_wallet, 'slots')
    casino_bet(bucky, bucky_tnb_wallet, 'slots')
    casino_bet(bucky, bucky_tnb_wallet, 'blackjack', status='open')

    plays = read()['plays']
    assert plays['hex'] == {'total': 3, 'week': 2}
    assert plays['backgammon'] == {'total': 1, 'week': 1}
    assert plays['checkers'] == {'total': 1, 'week': 1}
    assert plays['connect_five'] == {'total': 2, 'week': 2}
    assert plays['mancala'] == {'total': 0, 'week': 0}
    assert plays['slots'] == {'total': 2, 'week': 2}
    assert plays['blackjack'] == {'total': 1, 'week': 1}
    assert set(plays) == BOARD_GAMES | {'slots', 'blackjack', 'cometline', 'hearthfront', 'startrail'}


def test_earners_are_ranked_across_games_and_wins_listed_newest_first(bucky_tnb_wallet, dmitry_tnb_wallet):
    bucky, dmitry = bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner
    stranger = baker.make('users.User', username='zed')
    contribute(user=bucky, amount=1000, request_id=uuid4())
    for match_id, (game, user) in enumerate(
        [('hex', dmitry), ('checkers', dmitry), ('hex', bucky), ('mancala', stranger), ('reversi', dmitry)], start=1
    ):
        assert settle_computer_reward(game=game, match_id=match_id, user_id=user.pk, won=True)['status'] == 'paid'
    # A loss and a win the fund could not pay are decisions too, but nobody earned anything
    settle_computer_reward(game='hex', match_id=50, user_id=stranger.pk, won=False)

    data = read()
    assert [
        (row['rank'], row['user']['username'], row['total_earned'], row['rewarded_wins']) for row in data['top_earners']
    ] == [
        (1, 'dmitry', 300, 3),
        (2, 'bucky', 100, 1),
        (2, 'zed', 100, 1),
    ]
    assert data['top_earners'][0]['user'] == {'id': dmitry.pk, 'username': 'dmitry', 'avatar': None}
    assert [(row['game'], row['user']['username'], row['amount']) for row in data['latest_wins']] == [
        ('reversi', 'dmitry', 100),
        ('mancala', 'zed', 100),
        ('hex', 'bucky', 100),
        ('checkers', 'dmitry', 100),
        ('hex', 'dmitry', 100),
    ]
    assert data['latest_wins'][0]['created_date'] == GameRewardDecision.objects.get(game='reversi').created_date


def test_only_the_newest_wins_and_the_highest_earners_are_listed(bucky_tnb_wallet):
    Wallet.objects.filter(pk=bucky_tnb_wallet.pk).update(balance=5000)
    contribute(user=bucky_tnb_wallet.owner, amount=5000, request_id=uuid4())
    for index in range(8):
        user = baker.make('users.User', username=f'player{index}')
        for match_id in range(index + 1):
            settle_computer_reward(game='hex', match_id=index * 10 + match_id, user_id=user.pk, won=index < 7)
    data = read()
    assert [row['user']['username'] for row in data['top_earners']] == [f'player{index}' for index in (6, 5, 4, 3, 2)]
    assert len(data['latest_wins']) == hub.LATEST_WINS
    assert {row['user']['username'] for row in data['latest_wins']} == {'player6'}


def test_avatars_are_full_addresses(bucky_tnb_wallet):
    bucky, other = bucky_tnb_wallet.owner, baker.make('users.User')
    bucky.avatar = 'images/bucky.png'
    bucky.save()
    contribute(user=bucky, amount=100, request_id=uuid4())
    settle_computer_reward(game='hex', match_id=1, user_id=bucky.pk, won=True)
    match(HexMatch, ('red', 'blue'), other, bucky)

    data = read(other)
    address = 'http://localhost:8000/media/images/bucky.png'
    assert data['top_earners'][0]['user']['avatar'] == address
    assert data['latest_wins'][0]['user']['avatar'] == address
    assert data['your_matches'][0]['opponent']['avatar'] == address


def test_shared_figures_are_kept_while_a_visitors_own_matches_are_always_current(bucky, dmitry):
    assert read(bucky)['plays']['hex'] == {'total': 0, 'week': 0}
    created = match(HexMatch, ('red', 'blue'), bucky, dmitry)

    data = read(bucky)
    assert data['plays']['hex'] == {'total': 0, 'week': 0}
    assert [row['id'] for row in data['your_matches']] == [created.pk]
    with CaptureQueriesContext(connection) as queries:
        assert read()['your_matches'] == []
    # A visitor with nothing of their own costs the database nothing while the figures are kept
    assert statements(queries) == []

    cache.clear()
    assert read()['plays']['hex'] == {'total': 1, 'week': 1}


def test_a_member_sees_their_open_matches_and_who_they_wait_for(bucky, dmitry, tnb_currency):
    now = timezone.now()
    hex_sides = ('red', 'blue')
    invitation = match(HexMatch, hex_sides, dmitry, bucky, status='pending', expires_at=now + timedelta(minutes=5))
    sent = match(HexMatch, hex_sides, bucky, dmitry, status='pending', expires_at=now + timedelta(minutes=5))
    # Nobody can answer an invitation that has run out, even before the sweep closes it
    match(HexMatch, hex_sides, dmitry, bucky, status='pending', expires_at=now - timedelta(seconds=1))
    match(HexMatch, hex_sides, bucky, dmitry, status='finished')
    computer = match(HexMatch, hex_sides, bucky, active_side='blue')
    my_move = match(CheckersMatch, ('white', 'black'), dmitry, bucky, active_side='black')
    their_move = match(MancalaMatch, ('host', 'guest'), bucky, dmitry, active_side='guest')
    # Both hosts chose to play second. The invited player opens as Black in Reversi and White in Chess.
    reversi = match(ReversiMatch, ('host', 'guest'), dmitry, bucky, host_side='white', active_side='black')
    chess = match(ChessMatch, ('host', 'guest'), dmitry, bucky, host_side='black', active_side='white')
    dots = match(DotsAndBoxesMatch, ('blue', 'red'), bucky, dmitry, active_side='red')
    # A double waits for the member it was offered to, although the other one has the dice
    doubled = match(BackgammonMatch, ('white', 'black'), bucky, dmitry, active_side='black', double_offered_by='black')
    between = match(BackgammonMatch, ('white', 'black'), dmitry, bucky, status='between_games')
    placing = match(BattleshipMatch, ('host', 'guest'), bucky, dmitry, phase='placing', fleet_guest=[{'cells': [1]}])
    placed = match(BattleshipMatch, ('host', 'guest'), dmitry, bucky, phase='placing', fleet_guest=[{'cells': [1]}])
    five = connect_five(bucky, dmitry, active_player=dmitry, currency=tnb_currency)
    five_computer = connect_five(bucky)
    connect_five(bucky, dmitry, currency=tnb_currency, status='finished_timeout')
    received = challenge(dmitry, bucky, tnb_currency)
    challenge(dmitry, bucky, tnb_currency, minutes=-1)
    challenge(dmitry, bucky, tnb_currency, status='declined')
    # Other members' matches are theirs alone
    match(HexMatch, hex_sides, dmitry, baker.make('users.User'))

    read()
    with CaptureQueriesContext(connection) as queries:
        data = read(bucky)
    # One per board game plus Connect Five invitations, poker tables and the casino.
    assert len(statements(queries)) == len(BOARD_GAMES) + 4

    def state(game, match_id):
        row = entry(data, game, match_id)
        return row['status'], row['your_turn'], row['needs_response'], row['opponent'] and row['opponent']['username']

    assert state('hex', invitation.pk) == ('pending', False, True, 'dmitry')
    assert state('hex', sent.pk) == ('pending', False, False, 'dmitry')
    assert state('hex', computer.pk) == ('active', True, False, None)
    assert entry(data, 'hex', computer.pk)['mode'] == 'computer'
    assert state('checkers', my_move.pk) == ('active', True, False, 'dmitry')
    assert state('chess', chess.pk) == ('active', True, False, 'dmitry')
    assert state('mancala', their_move.pk) == ('active', False, False, 'dmitry')
    assert state('reversi', reversi.pk) == ('active', True, False, 'dmitry')
    assert state('dots_and_boxes', dots.pk) == ('active', False, False, 'dmitry')
    assert state('backgammon', doubled.pk) == ('active', True, False, 'dmitry')
    assert state('backgammon', between.pk) == ('active', True, False, 'dmitry')
    assert state('battleship', placing.pk) == ('active', True, False, 'dmitry')
    assert state('battleship', placed.pk) == ('active', False, False, 'dmitry')
    assert state('connect_five', five.pk) == ('active', False, False, 'dmitry')
    assert state('connect_five', five_computer.pk) == ('active', True, False, None)
    assert state('connect_five', received.pk) == ('pending', False, True, 'dmitry')
    assert len(data['your_matches']) == 15
    # Whatever waits for the member comes before what waits for somebody else
    waiting = [row['needs_response'] or row['your_turn'] for row in data['your_matches']]
    assert waiting == sorted(waiting, reverse=True)
    assert waiting.count(True) == 10

    theirs = read(dmitry)
    assert entry(theirs, 'hex', invitation.pk)['needs_response'] is False
    assert entry(theirs, 'hex', sent.pk)['needs_response'] is True
    assert entry(theirs, 'checkers', my_move.pk)['your_turn'] is False
    assert entry(theirs, 'chess', chess.pk)['your_turn'] is False
    assert entry(theirs, 'mancala', their_move.pk)['your_turn'] is True
    assert entry(theirs, 'backgammon', doubled.pk)['your_turn'] is False
    assert entry(theirs, 'battleship', placed.pk)['your_turn'] is True
    assert entry(theirs, 'connect_five', five.pk)['your_turn'] is True
    assert entry(theirs, 'connect_five', five.pk)['opponent']['username'] == 'bucky'
    assert read()['your_matches'] == []


def test_a_guest_sees_only_the_games_of_their_own_session():
    def guest():
        client = APIClient()
        token = client.post('/api/guest-games/session', {}, format='json').data['token']
        client.credentials(HTTP_X_GUEST_TOKEN=token)
        return client

    owner = guest()
    with (
        patch('thenewboston.hex.services.queue_computer'),
        patch('thenewboston.connect_five.services.computer.queue_computer_turn'),
    ):
        created = owner.post('/api/hex/matches', {'request_id': str(uuid4()), 'mode': 'computer'}, format='json')
        five = owner.post('/api/connect-five/matches/computer', {'request_id': str(uuid4())}, format='json')
    assert created.status_code == 201, created.data
    assert five.status_code == 201, five.data

    data = read(client=owner)
    assert [
        (row['game'], row['id'], row['mode'], row['opponent'], row['your_turn']) for row in data['your_matches']
    ] == [
        ('connect_five', five.data['id'], 'computer', None, True),
        ('hex', created.data['id'], 'computer', None, True),
    ]
    assert data['open_casino_game'] is None
    assert read(client=guest())['your_matches'] == []

    # A token that no longer works is a visitor with nothing to resume, not an error
    stale = APIClient()
    stale.credentials(HTTP_X_GUEST_TOKEN='not-a-token')
    assert read(client=stale)['your_matches'] == []


def test_an_open_casino_game_is_named_for_its_member_alone(bucky, dmitry, bucky_tnb_wallet):
    casino_bet(bucky, bucky_tnb_wallet, 'slots')
    assert read(bucky)['open_casino_game'] is None
    casino_bet(bucky, bucky_tnb_wallet, 'blackjack', status='open')
    assert read(bucky)['open_casino_game'] == 'blackjack'
    assert read(dmitry)['open_casino_game'] is None
    assert read()['open_casino_game'] is None


def test_chat_updates_include_only_actions_for_this_member_even_beyond_the_games_preview(bucky, dmitry):
    now = timezone.now()
    sides = ('white', 'black')
    turn = match(CheckersMatch, sides, dmitry, bucky, active_side='black', turn_started_at=now)
    finished = match(CheckersMatch, sides, bucky, dmitry, status='finished')
    invite = match(CheckersMatch, sides, dmitry, bucky, status='pending', expires_at=now + timedelta(minutes=1))
    rematch = match(
        CheckersMatch,
        sides,
        dmitry,
        bucky,
        status='pending',
        rematch_of=finished,
        expires_at=now + timedelta(minutes=1),
    )
    match(CheckersMatch, sides, dmitry, bucky, status='pending', expires_at=now)
    match(CheckersMatch, sides, dmitry, bucky, active_side='black', turn_started_at=now - timedelta(hours=1))
    match(CheckersMatch, sides, bucky, dmitry, status='pending', expires_at=now + timedelta(minutes=1))
    match(CheckersMatch, sides, dmitry, baker.make('users.User'), active_side='black')
    for _ in range(hub.OPEN_PER_GAME):
        match(CheckersMatch, sides, bucky, dmitry, active_side='black')

    with CaptureQueriesContext(connection) as queries:
        updates = hub.game_updates(bucky, now)
    assert len(statements(queries)) == len(BOARD_GAMES) + 2
    assert sorted(updates, key=lambda item: item['id']) == [
        {
            'game': 'checkers',
            'id': game.pk,
            'kind': kind,
            'mode': 'human',
            'opponent': 'dmitry',
            'updated_at': game.modified_date,
        }
        for game, kind in [(turn, 'turn'), (invite, 'invite'), (rematch, 'rematch')]
    ]


def test_chat_turns_respect_sides_clocks_and_placement(bucky, dmitry):
    now = timezone.now()
    match(ChessMatch, ('host', 'guest'), dmitry, bucky, host_side='black', active_side='white')
    match(ReversiMatch, ('host', 'guest'), bucky, dmitry, host_side='black', active_side='black')
    match(MancalaMatch, ('host', 'guest'), bucky, dmitry, active_side='guest')
    match(DotsAndBoxesMatch, ('blue', 'red'), bucky, dmitry, active_side='blue')
    match(HexMatch, ('red', 'blue'), bucky, active_side='red')
    match(HexMatch, ('red', 'blue'), bucky, active_side='blue')
    match(BackgammonMatch, ('white', 'black'), bucky, dmitry, active_side='black', double_offered_by='black')
    match(
        BattleshipMatch,
        ('host', 'guest'),
        bucky,
        dmitry,
        phase='placing',
        placement_deadline=now + timedelta(minutes=1),
    )
    match(BattleshipMatch, ('host', 'guest'), bucky, dmitry, phase='placing', placement_deadline=now)
    match(BattleshipMatch, ('host', 'guest'), bucky, dmitry, phase='placing', fleet_host=[{'cells': [1]}])
    with CaptureQueriesContext(connection) as queries:
        updates = hub.game_updates(bucky, now)
    assert len(statements(queries)) == len(BOARD_GAMES) + 2
    assert sorted(item['game'] for item in updates) == [
        'backgammon',
        'battleship',
        'chess',
        'dots_and_boxes',
        'hex',
        'reversi',
    ]
    assert all(item['kind'] == 'turn' for item in updates)
    computer = next(item for item in updates if item['game'] == 'hex')
    assert computer['opponent'] is None and computer['mode'] == 'computer'


def test_chat_connect_five_rematch_has_no_deadline_but_regular_invites_and_turns_do(bucky, dmitry, tnb_currency):
    finished = connect_five(bucky, dmitry, currency=tnb_currency, status='finished_resign')
    rematch = challenge(dmitry, bucky, tnb_currency, minutes=-1)
    rematch.rematch_for = finished
    rematch.save()
    challenge(dmitry, bucky, tnb_currency, minutes=-1)
    challenge(bucky, dmitry, tnb_currency)
    invite = challenge(dmitry, bucky, tnb_currency)
    turn = connect_five(dmitry, bucky, active_player=bucky, currency=tnb_currency)
    turn.clock_b_remaining_ms = 300000
    turn.save()
    expired = connect_five(bucky, active_player=bucky)
    expired.turn_started_at = timezone.now() - timedelta(minutes=1)
    expired.save()
    with CaptureQueriesContext(connection) as queries:
        updates = hub.game_updates(bucky, timezone.now())
    assert len(statements(queries)) == len(BOARD_GAMES) + 2
    assert {(item['kind'], item['id']) for item in updates} == {
        ('turn', turn.pk),
        ('rematch', rematch.pk),
        ('invite', invite.pk),
    }
    assert all(item['game'] == 'connect_five' and item['opponent'] == 'dmitry' for item in updates)


def test_chat_poker_actions_are_for_current_members_and_only_while_actionable(bucky, dmitry):
    now = timezone.now()

    def table(position, *, status='playing', deadline=None, left=False):
        game = PokerTable.objects.create(
            creator=dmitry,
            request_id=uuid4(),
            mode='private',
            status=status,
            hand={'turn': 1, 'seats': ['private data']},
            deadline=deadline,
        )
        PokerMember.objects.create(table=game, user=dmitry, position=0)
        PokerMember.objects.create(table=game, user=bucky, position=position, left=left)
        return game

    invite = table(None, status='waiting')
    turn = table(1, deadline=now + timedelta(seconds=30))
    table(1, deadline=now)
    table(2)
    table(1, left=True)
    table(None, status='closed')
    # A seat cannot be taken in the middle of a hand.
    table(None)
    with CaptureQueriesContext(connection) as queries:
        updates = hub.game_updates(bucky, now)
    assert len(statements(queries)) == len(BOARD_GAMES) + 2
    assert {(item['kind'], item['id'], item['opponent']) for item in updates} == {
        ('turn', turn.pk, None),
        ('invite', invite.pk, 'dmitry'),
    }
    assert all(item['game'] == 'texas_holdem' and item['mode'] == 'human' for item in updates)
    assert 'private data' not in str(updates)
