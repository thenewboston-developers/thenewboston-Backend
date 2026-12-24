"""What a member has played, as their profile shows it: board game results, recent matches and casino games."""

from datetime import timedelta
from uuid import uuid4

import pytest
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
from thenewboston.connect_five.enums import MatchStatus
from thenewboston.connect_five.models import ConnectFiveChallenge, ConnectFiveMatch, ConnectFiveStats
from thenewboston.dots_and_boxes.models import DotsAndBoxesMatch
from thenewboston.game_rewards.models import GameFund, GameRewardDecision
from thenewboston.hex.models import HexMatch
from thenewboston.mancala.models import MancalaMatch
from thenewboston.reversi.models import ReversiMatch
from thenewboston.users import gaming

pytestmark = pytest.mark.django_db

NOW = timezone.now()


def overview(user, client=None):
    response = (client or APIClient()).get(f'/api/user/{user.pk}/games')
    assert response.status_code == 200, response.data
    return response.data


def match(model, sides, creator, opponent=None, *, winner=None, hours_ago=1, status='finished', **fields):
    """A match between the member who made it and the member they invited, or the computer when nobody was."""
    first, second = sides
    return model.objects.create(
        **{first: creator, second: opponent},
        mode='human' if opponent else 'computer',
        status=status,
        winner=winner,
        finished_at=NOW - timedelta(hours=hours_ago) if status == 'finished' else None,
        **fields,
    )


def connect_five(player, opponent=None, *, winner=None, winner_side=None, hours_ago=1, status=None, currency=None):
    fields = {'clock_a_remaining_ms': 1, 'clock_b_remaining_ms': 1, 'max_spend_amount': 0, 'time_limit_seconds': 300}
    if opponent:
        fields['challenge'] = ConnectFiveChallenge.objects.create(
            challenger=player,
            opponent=opponent,
            currency=currency,
            stake_amount=0,
            max_spend_amount=0,
            time_limit_seconds=300,
            expires_at=NOW,
        )
    else:
        fields['request_id'] = uuid4()
    return ConnectFiveMatch.objects.create(
        player_a=player,
        player_b=opponent,
        mode='human' if opponent else 'computer',
        status=status or MatchStatus.FINISHED_CONNECT5,
        winner=winner,
        winner_side=winner_side,
        finished_at=NOW - timedelta(hours=hours_ago),
        **fields,
    )


def results(data, game):
    row = next(row for row in data['games'] if row['game'] == game)
    return row['played'], row['won'], row['lost'], row['drawn']


def test_a_member_who_has_played_nothing_has_an_empty_overview(bucky):
    career = {
        'level': {
            'level': 1,
            'title': 'Newcomer',
            'xp': 0,
            'floor': 0,
            'ceiling': 500,
            'next_title': {'level': 2, 'title': 'Homesteader', 'xp': 500},
        },
        'totals': dict.fromkeys(
            (
                'xp',
                'tournaments',
                'wins',
                'awards',
                'gathered',
                'crafted',
                'built',
                'settled',
                'firepower',
                'defense',
                'traded',
            ),
            0,
        ),
    }
    assert overview(bucky) == {
        'tribes': {
            'tournaments': [],
            'summary': {'entered': 0, 'finished': 0, 'best': None, 'awards': 0},
            'career': career,
        },
        'games': [],
        'recent': [],
        'casino': [],
        'puzzles': [],
    }
    assert APIClient().get(f'/api/user/{bucky.pk + 1000}/games').status_code == 404


def test_quick_checkers_practice_does_not_change_public_results(bucky):
    match(
        CheckersMatch,
        ('white', 'black'),
        bucky,
        winner='white',
        quick_play=True,
        difficulty='easy',
        time_limit_seconds=300,
    )
    full = match(CheckersMatch, ('white', 'black'), bucky, winner='black')
    data = overview(bucky)
    assert results(data, 'checkers') == (1, 0, 1, 0)
    assert [result['id'] for result in data['recent']] == [full.pk]


def test_each_board_game_counts_finished_matches_by_who_won(bucky, dmitry):
    hex_sides = ('red', 'blue')
    match(HexMatch, hex_sides, bucky, dmitry, winner='red')
    match(HexMatch, hex_sides, dmitry, bucky, winner='red')
    match(HexMatch, hex_sides, bucky, winner='blue')
    # Matches that never finished are not results
    match(HexMatch, hex_sides, bucky, dmitry, status='active')
    match(HexMatch, hex_sides, bucky, dmitry, status='declined')
    match(BackgammonMatch, ('white', 'black'), bucky, dmitry, status='between_games')
    match(BackgammonMatch, ('white', 'black'), dmitry, bucky, winner='black')
    match(BattleshipMatch, ('host', 'guest'), bucky, winner='host')
    match(CheckersMatch, ('white', 'black'), bucky, dmitry, winner='black')
    match(DotsAndBoxesMatch, ('blue', 'red'), dmitry, bucky, winner='blue')
    match(DotsAndBoxesMatch, ('blue', 'red'), dmitry, bucky, winner='red')
    # A finished match without a winner is a draw
    match(MancalaMatch, ('host', 'guest'), bucky, dmitry)

    mine, theirs = overview(bucky), overview(dmitry)
    assert results(mine, 'hex') == (3, 1, 2, 0)
    assert results(theirs, 'hex') == (2, 1, 1, 0)
    assert results(mine, 'backgammon') == (1, 1, 0, 0)
    assert results(theirs, 'backgammon') == (1, 0, 1, 0)
    assert results(mine, 'battleship') == (1, 1, 0, 0)
    assert results(mine, 'checkers') == (1, 0, 1, 0)
    assert results(theirs, 'checkers') == (1, 1, 0, 0)
    assert results(mine, 'dots_and_boxes') == (2, 1, 1, 0)
    assert results(mine, 'mancala') == results(theirs, 'mancala') == (1, 0, 0, 1)
    # The most played first, then by name. Games never finished are not listed.
    assert [row['game'] for row in mine['games']] == [
        'hex',
        'dots_and_boxes',
        'backgammon',
        'battleship',
        'checkers',
        'mancala',
    ]
    assert 'battleship' not in [row['game'] for row in theirs['games']]


@pytest.mark.parametrize('game, model', [('chess', ChessMatch), ('reversi', ReversiMatch)])
def test_the_winner_is_decided_by_the_color_each_player_holds(game, model, bucky, dmitry):
    sides = ('host', 'guest')
    match(model, sides, bucky, dmitry, winner='white', host_side='white')
    match(model, sides, dmitry, bucky, winner='white', host_side='black', hours_ago=2)
    match(model, sides, dmitry, bucky, winner='black', host_side='black', hours_ago=3)
    match(model, sides, bucky, winner='white', host_side='black', hours_ago=4)
    match(model, sides, bucky, dmitry, host_side='black', hours_ago=5)
    mine, theirs = overview(bucky), overview(dmitry)
    assert results(mine, game) == (5, 2, 2, 1)
    assert results(theirs, game) == (4, 1, 2, 1)
    assert [row['result'] for row in mine['recent']] == ['won', 'won', 'lost', 'lost', 'drawn']
    assert [row['result'] for row in theirs['recent']] == ['lost', 'lost', 'won', 'drawn']


def test_connect_five_names_its_winner_and_carries_the_rating(bucky, dmitry, tnb_currency):
    connect_five(bucky, dmitry, winner=bucky, currency=tnb_currency)
    connect_five(dmitry, bucky, winner=dmitry, status=MatchStatus.FINISHED_TIMEOUT, hours_ago=2, currency=tnb_currency)
    connect_five(bucky, winner=bucky, winner_side='a', hours_ago=3)
    connect_five(bucky, winner_side='b', status=MatchStatus.FINISHED_RESIGN, hours_ago=4)
    connect_five(bucky, dmitry, status=MatchStatus.CANCELLED, currency=tnb_currency)
    connect_five(bucky, dmitry, status=MatchStatus.ACTIVE, currency=tnb_currency)
    baker.make(ConnectFiveStats, user=bucky, elo=1520, matches_played=2)
    baker.make(ConnectFiveStats, user=dmitry, elo=1480, matches_played=2)
    baker.make(ConnectFiveStats, elo=1600, matches_played=5)
    # A member who never finished a rated match holds no place
    baker.make(ConnectFiveStats, elo=1900, matches_played=0)
    mine, theirs = overview(bucky), overview(dmitry)
    assert results(mine, 'connect_five') == (4, 2, 2, 0)
    assert results(theirs, 'connect_five') == (2, 1, 1, 0)
    assert (mine['games'][0]['rating'], mine['games'][0]['rating_rank']) == (1520, 2)
    assert (theirs['games'][0]['rating'], theirs['games'][0]['rating_rank']) == (1480, 3)
    assert [(row['result'], row['mode']) for row in mine['recent']] == [
        ('won', 'human'),
        ('lost', 'human'),
        ('won', 'computer'),
        ('lost', 'computer'),
    ]


def test_recent_matches_are_the_newest_across_games_with_who_was_played(bucky, dmitry, monkeypatch):
    monkeypatch.setattr(gaming, 'RECENT', 3)
    oldest = match(HexMatch, ('red', 'blue'), bucky, dmitry, winner='red', hours_ago=9)
    lost = match(CheckersMatch, ('white', 'black'), dmitry, bucky, winner='white', hours_ago=3)
    computer = match(MancalaMatch, ('host', 'guest'), bucky, hours_ago=2)
    newest = match(HexMatch, ('red', 'blue'), dmitry, bucky, winner='blue', hours_ago=1)
    opponent = {'id': dmitry.pk, 'username': 'dmitry', 'avatar': None}
    recent = overview(bucky)['recent']
    assert [(row['game'], row['id'], row['result'], row['mode'], row['opponent']) for row in recent] == [
        ('hex', newest.pk, 'won', 'human', opponent),
        ('mancala', computer.pk, 'drawn', 'computer', None),
        ('checkers', lost.pk, 'lost', 'human', opponent),
    ]
    assert oldest.pk not in [row['id'] for row in recent if row['game'] == 'hex']
    assert recent[0]['finished_at'] == newest.finished_at
    assert overview(bucky)['games'][0]['last_played_at'] == newest.finished_at


def test_rewards_from_the_game_fund_are_counted_for_each_game(bucky, dmitry, bucky_tnb_wallet):
    match(HexMatch, ('red', 'blue'), bucky, winner='red')
    match(MancalaMatch, ('host', 'guest'), bucky, winner='host')
    fund, _ = GameFund.objects.update_or_create(
        pk=1, defaults={'balance': 0, 'total_deposited': 300, 'total_paid': 300}
    )
    for game, match_id, status, amount in (
        ('hex', 1, 'paid', 100),
        ('hex', 2, 'paid', 100),
        ('hex', 3, 'fund_empty', 0),
        ('checkers', 4, 'paid', 100),
    ):
        GameRewardDecision.objects.create(
            fund=fund,
            user=bucky,
            wallet=bucky_tnb_wallet if amount else None,
            game=game,
            match_id=match_id,
            status=status,
            amount=amount,
        )
    games = {row['game']: row['earned'] for row in overview(bucky)['games']}
    assert games == {'hex': 200, 'mancala': 0}


def test_the_casino_is_listed_by_rounds_and_never_by_money(bucky, bucky_tnb_wallet):
    fund, _ = CasinoFund.objects.get_or_create(pk=1)

    def bet(game, *, status='settled'):
        settled = status == 'settled'
        return CasinoBet.objects.create(
            fund=fund,
            user=bucky,
            wallet=bucky_tnb_wallet,
            request_id=uuid4(),
            request_fingerprint='f',
            game=game,
            rules_version=1,
            amount=25,
            total_stake=25,
            house_exposure=100,
            status=status,
            payout=50 if settled else 0,
            settlement_reason='resolved' if settled else '',
            settled_at=NOW if settled else None,
            commitment=CasinoCommitment.objects.create(
                user=bucky, server_seed_hash='h', encrypted_server_seed='e', expires_at=NOW
            ),
            client_seed='c',
            revealed_server_seed='s' if settled else '',
        )

    for game in ('slots', 'slots', 'slots', 'blackjack', 'roulette', 'roulette'):
        bet(game)
    # A round still being played is not counted yet
    bet('blackjack', status='open')
    casino = overview(bucky)['casino']
    assert [(row['game'], row['rounds']) for row in casino] == [('slots', 3), ('roulette', 2), ('blackjack', 1)]
    assert all(set(row) == {'game', 'rounds', 'last_played_at'} for row in casino)


def test_the_overview_takes_the_same_number_of_queries_however_much_was_played(bucky, dmitry):
    match(HexMatch, ('red', 'blue'), bucky, dmitry, winner='red')
    with CaptureQueriesContext(connection) as few:
        overview(bucky)
    for hours_ago in range(2, 30):
        match(HexMatch, ('red', 'blue'), bucky, dmitry, winner='red', hours_ago=hours_ago)
    with CaptureQueriesContext(connection) as many:
        overview(bucky)
    assert len(many) == len(few)
