"""What a member has played, as their public profile shows it.

Their record in Tribes, their results in each board game, the matches they finished most recently, and which casino
games they have played. Board games count finished matches only, against members and against the computer alike. The
casino is listed by rounds alone: what a member staked and what it paid stay with them.
"""

from dataclasses import dataclass

from django.core.files.storage import default_storage
from django.db.models import Count, F, Max, Q, Sum

from thenewboston.backgammon.models import BackgammonMatch
from thenewboston.battleship.models import BattleshipMatch
from thenewboston.casino.models import CasinoBet
from thenewboston.checkers.models import CheckersMatch
from thenewboston.chess.models import ChessMatch
from thenewboston.connect_five.enums import MatchStatus
from thenewboston.connect_five.models import ConnectFiveMatch, ConnectFiveStats
from thenewboston.dots_and_boxes.models import DotsAndBoxesMatch
from thenewboston.game_rewards.models import GameRewardDecision
from thenewboston.hex.models import HexMatch
from thenewboston.mancala.models import MancalaMatch
from thenewboston.reversi.models import ReversiMatch
from thenewboston.startrail.models import StartrailResult
from thenewboston.startrail.rules import TOTAL_STARS
from thenewboston.tribes.profile import player_record

# The most finished matches a profile lists, newest first
RECENT = 10

CONNECT_FIVE_FINISHED = (
    MatchStatus.FINISHED_CONNECT5,
    MatchStatus.FINISHED_FULL_BOARD,
    MatchStatus.FINISHED_RESIGN,
    MatchStatus.FINISHED_TIMEOUT,
)


@dataclass(frozen=True)
class BoardGame:
    """A two-player game whose matches name their players by side and their winner by the side's name.

    `first` is the side of the member who made the match and `second` the side of the member they invited, which is
    empty against the computer. A finished match without a winner is a draw.
    """

    key: str
    model: type
    first: str
    second: str
    # Skip large game records when a profile or the Games hub needs only a summary.
    detail_fields: tuple[str, ...] = ()

    def finished(self, user_id):
        return self.model.objects.filter(
            Q(**{f'{self.first}_id': user_id}) | Q(**{f'{self.second}_id': user_id}), status='finished'
        )

    def won(self, user_id):
        return Q(**{f'{self.first}_id': user_id, 'winner': self.first}) | Q(
            **{f'{self.second}_id': user_id, 'winner': self.second}
        )

    def drawn(self, user_id):
        return Q(winner__isnull=True)

    def result(self, match, user_id):
        if match.winner is None:
            return 'drawn'
        side = self.first if getattr(match, f'{self.first}_id') == user_id else self.second
        return 'won' if match.winner == side else 'lost'

    def recent(self, user_id):
        matches = (
            self.finished(user_id)
            .defer(*self.detail_fields)
            .select_related(self.first, self.second)
            .order_by('-finished_at', '-id')
        )
        return [
            {
                'game': self.key,
                'id': match.pk,
                'result': self.result(match, user_id),
                'mode': match.mode,
                'opponent': getattr(
                    match, self.second if getattr(match, f'{self.first}_id') == user_id else self.first
                ),
                'finished_at': match.finished_at or match.modified_date,
            }
            for match in matches[:RECENT]
        ]


class ColorChoiceGame(BoardGame):
    """Chess and Reversi name the winning color, and the creator picks theirs (`host_side`)."""

    def won(self, user_id):
        return Q(host_id=user_id, winner=F('host_side')) | (
            Q(guest_id=user_id, winner__isnull=False) & ~Q(winner=F('host_side'))
        )

    def result(self, match, user_id):
        if match.winner is None:
            return 'drawn'
        return 'won' if (match.winner == match.host_side) == (match.host_id == user_id) else 'lost'


class Checkers(BoardGame):
    def finished(self, user_id):
        # The guided endgame is practice, so it cannot inflate a player's win record.
        return super().finished(user_id).filter(quick_play=False)


class ConnectFive(BoardGame):
    """Connect Five names the winning member. Against the computer it names the winning side: `a` is the member."""

    def finished(self, user_id):
        return self.model.objects.filter(
            Q(player_a_id=user_id) | Q(player_b_id=user_id), status__in=CONNECT_FIVE_FINISHED
        )

    def won(self, user_id):
        return Q(winner_id=user_id)

    def drawn(self, user_id):
        return Q(winner__isnull=True, winner_side__isnull=True)

    def result(self, match, user_id):
        if match.winner_id == user_id:
            return 'won'
        return 'drawn' if match.winner_id is None and match.winner_side is None else 'lost'


BOARD_GAMES = (
    BoardGame('backgammon', BackgammonMatch, 'white', 'black'),
    BoardGame('battleship', BattleshipMatch, 'host', 'guest'),
    Checkers('checkers', CheckersMatch, 'white', 'black'),
    ColorChoiceGame('chess', ChessMatch, 'host', 'guest', detail_fields=('position', 'history')),
    ConnectFive('connect_five', ConnectFiveMatch, 'player_a', 'player_b'),
    BoardGame('dots_and_boxes', DotsAndBoxesMatch, 'blue', 'red'),
    BoardGame('hex', HexMatch, 'red', 'blue'),
    BoardGame('mancala', MancalaMatch, 'host', 'guest'),
    ColorChoiceGame('reversi', ReversiMatch, 'host', 'guest'),
)


def _avatar(user, request):
    if not user.avatar:
        return None
    url = default_storage.url(user.avatar.name)
    return request.build_absolute_uri(url) if request else url


def _board_games(user_id):
    """The member's results in each board game they have finished a match of, the most played first."""
    earned = dict(
        GameRewardDecision.objects.filter(user_id=user_id, status='paid')
        .values_list('game')
        .annotate(earned=Sum('amount'))
    )
    games = []
    for game in BOARD_GAMES:
        totals = game.finished(user_id).aggregate(
            played=Count('pk'),
            won=Count('pk', filter=game.won(user_id)),
            drawn=Count('pk', filter=game.drawn(user_id)),
            last_played_at=Max('finished_at'),
        )
        if not totals['played']:
            continue
        games.append(
            {
                'game': game.key,
                **totals,
                'lost': totals['played'] - totals['won'] - totals['drawn'],
                # TNB the game rewards fund paid for wins against the computer
                'earned': earned.get(game.key, 0),
                'rating': None,
                'rating_rank': None,
            }
        )
    rated = ConnectFiveStats.objects.filter(user_id=user_id, matches_played__gt=0).first()
    for row in games:
        if rated and row['game'] == 'connect_five':
            row['rating'] = rated.elo
            # Their place on the Connect Five leaderboard. Equal ratings share a place.
            row['rating_rank'] = ConnectFiveStats.objects.filter(matches_played__gt=0, elo__gt=rated.elo).count() + 1
    return sorted(games, key=lambda row: (-row['played'], row['game']))


def _recent_matches(user_id, played, request):
    """The matches the member finished last, across every board game they have played."""
    matches = [match for game in BOARD_GAMES if game.key in played for match in game.recent(user_id)]
    matches.sort(key=lambda match: (match['finished_at'], match['game'], match['id']), reverse=True)
    return [
        {
            **match,
            'opponent': match['opponent']
            and {
                'id': match['opponent'].pk,
                'username': match['opponent'].username,
                'avatar': _avatar(match['opponent'], request),
            },
        }
        for match in matches[:RECENT]
    ]


def _casino(user_id):
    """The casino games the member has played and how many rounds of each, the most played first."""
    rows = (
        CasinoBet.objects.filter(user_id=user_id, status='settled')
        .values('game')
        .annotate(rounds=Count('pk'), last_played_at=Max('settled_at'))
    )
    return sorted(rows, key=lambda row: (-row['rounds'], row['game']))


def gaming_overview(user, request=None):
    games = _board_games(user.pk)
    return {
        'tribes': player_record(user.pk, request),
        'games': games,
        'recent': _recent_matches(user.pk, {row['game'] for row in games}, request),
        'casino': _casino(user.pk),
        'puzzles': _puzzles(user.pk),
    }


def _puzzles(user_id):
    """Saved daily completions, with each day counted once across rules versions."""
    totals = StartrailResult.objects.filter(user_id=user_id).aggregate(
        completed_days=Count('date', distinct=True),
        perfect_days=Count('date', filter=Q(stars=TOTAL_STARS), distinct=True),
        last_played_at=Max('modified_date'),
    )
    if not totals['completed_days']:
        return []
    earned = GameRewardDecision.objects.filter(user_id=user_id, game='startrail', status='paid').aggregate(
        total=Sum('amount', default=0)
    )['total']
    return [{'game': 'startrail', **totals, 'earned': earned}]
