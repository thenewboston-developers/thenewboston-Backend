"""What the Games page shows besides the catalogue itself.

The public part is the same for everyone and is kept for a few minutes: how often each game has been played, the
members the reward fund has paid the most, and its latest payouts. The personal part is read on every request: the
visitor's own matches that are waiting or still being played, and a casino game they left open, so the page can send
them straight back to it.
"""

from datetime import timedelta

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db.models import Case, Count, DateTimeField, F, OuterRef, Q, Sum, When
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from thenewboston.backgammon import services as backgammon
from thenewboston.battleship import services as battleship
from thenewboston.casino.models import CasinoBet
from thenewboston.checkers import services as checkers
from thenewboston.chess import services as chess
from thenewboston.cometline.models import Flight
from thenewboston.connect_five.models import ConnectFiveChallenge, ConnectFiveMatch
from thenewboston.dots_and_boxes import services as dots_and_boxes
from thenewboston.game_rewards.models import GameRewardDecision
from thenewboston.general.guest_games import guest_session
from thenewboston.hearthfront.models import Match as HearthfrontMatch
from thenewboston.hex import services as hex_game
from thenewboston.mancala import services as mancala
from thenewboston.reversi import services as reversi
from thenewboston.startrail.models import StartrailResult
from thenewboston.texas_holdem.models import PokerMember, PokerTable
from thenewboston.users.gaming import BOARD_GAMES
from thenewboston.users.models import User

CACHE_KEY = 'game_hub:public:v5'
CACHE_SECONDS = 180
# A match in one of these states never reached the board, so it does not count as a play
NEVER_PLAYED = ('pending', 'cancelled', 'declined', 'expired')
# A member's own match in one of these states is waiting for somebody: `between_games` is Backgammon only
OPEN = ('pending', 'active', 'between_games')
LATEST_WINS = 6
TOP_EARNERS = 5
# The most open matches one game adds to a visitor's list
OPEN_PER_GAME = 5
# Connect Five has separate challenges. The other board games share the same match service interface.
BOARD_SERVICES = {
    'backgammon': backgammon,
    'battleship': battleship,
    'checkers': checkers,
    'chess': chess,
    'dots_and_boxes': dots_and_boxes,
    'hex': hex_game,
    'mancala': mancala,
    'reversi': reversi,
}


def public_player(user, request=None):
    if user is None:
        return None
    avatar = default_storage.url(user.avatar.name) if user.avatar else None
    if avatar and request:
        avatar = request.build_absolute_uri(avatar)
    return {'id': user.pk, 'username': user.username, 'avatar': avatar}


def _plays(now):
    """How many times each game was played, in all and in the last seven days. Guest games count too."""
    recent = Count('pk', filter=Q(created_date__gte=now - timedelta(days=7)))
    plays = {
        game.key: game.model.objects.exclude(status__in=NEVER_PLAYED).aggregate(total=Count('pk'), week=recent)
        for game in BOARD_GAMES
    }
    for row in CasinoBet.objects.values('game').annotate(total=Count('pk'), week=recent):
        plays[row['game']] = {'total': row['total'], 'week': row['week']}
    poker = PokerTable.objects.filter(hand_number__gt=0).aggregate(total=Count('pk'), week=recent)
    if poker['total']:
        plays['texas_holdem'] = poker
    # Puzzles count saved daily completions, not retries or guest practice.
    puzzles = StartrailResult.objects.values('user_id', 'date').distinct()
    plays['startrail'] = {
        'total': puzzles.count(),
        'week': puzzles.filter(created_date__gte=now - timedelta(days=7)).count(),
    }
    plays['hearthfront'] = HearthfrontMatch.objects.aggregate(
        total=Count('pk'), week=Count('pk', filter=Q(created_at__gte=now - timedelta(days=7)))
    )
    plays['cometline'] = Flight.objects.aggregate(total=Count('pk'), week=recent)
    return plays


def _top_earners():
    """The members the reward fund has paid the most, across every game. Equal totals share a place.

    The coins picked up in Cometline are earnings, but no flight is a win.
    """
    earners = list(
        User.objects.filter(gamerewarddecision__status='paid')
        .only('id', 'username', 'avatar')
        .annotate(
            rewarded_wins=Count('gamerewarddecision', filter=~Q(gamerewarddecision__game='cometline')),
            total_earned=Sum('gamerewarddecision__amount'),
        )
        .order_by('-total_earned', 'username', 'id')[:TOP_EARNERS]
    )
    totals = [earner.total_earned for earner in earners]
    return [
        {
            'rank': totals.index(earner.total_earned) + 1,
            'rewarded_wins': earner.rewarded_wins,
            'total_earned': earner.total_earned,
            'user': public_player(earner),
        }
        for earner in earners
    ]


def _latest_wins():
    decisions = (
        GameRewardDecision.objects.filter(status='paid')
        .exclude(game='cometline')
        .select_related('user')
        .annotate(
            paid_at=Case(
                When(game='startrail', then=F('modified_date')), default=F('created_date'), output_field=DateTimeField()
            )
        )
        .order_by('-paid_at', '-pk')[:LATEST_WINS]
    )
    return [
        {
            'amount': decision.amount,
            'created_date': decision.paid_at,
            'game': decision.game,
            'user': public_player(decision.user),
        }
        for decision in decisions
    ]


def _public(now):
    summary = cache.get(CACHE_KEY)
    if summary is None:
        summary = {'latest_wins': _latest_wins(), 'plays': _plays(now), 'top_earners': _top_earners()}
        cache.set(CACHE_KEY, summary, CACHE_SECONDS)
    return summary


def _absolute(rows, request):
    """Stored avatar paths become full addresses for the host that asked, which the shared copy cannot know."""
    return [
        {
            **row,
            'user': {
                **row['user'],
                'avatar': row['user']['avatar'] and request.build_absolute_uri(row['user']['avatar']),
            },
        }
        for row in rows
    ]


def _entry(game, match, *, mode, needs_response, opponent, status, your_turn):
    return {
        'game': game,
        'id': match.pk,
        'mode': mode,
        'needs_response': needs_response,
        'opponent': opponent,
        'started_at': match.created_date,
        'status': status,
        'your_turn': your_turn,
    }


def _your_turn(game, match, side):
    if match.status == 'between_games':
        # Either member may start the next Backgammon game.
        return True
    if game.key == 'battleship' and match.phase == 'placing':
        return not getattr(match, f'fleet_{side}')
    return side == (backgammon.clock_side(match) if game.key == 'backgammon' else match.active_side)


def _open_boards(game, user, session=None):
    if session:
        mine = Q(guest_session=session)
    else:
        mine = Q(**{f'{game.first}_id': user.pk}) | Q(**{f'{game.second}_id': user.pk})
    return game.model.objects.filter(mine, status__in=OPEN).select_related(game.first, game.second)


def _board_matches(game, user, session, now, request):
    """The visitor's open matches in a game whose matches name both members by side and the side to move."""
    matches = _open_boards(game, user, session).defer(*game.detail_fields)
    entries = []
    for match in matches.order_by('-pk')[:OPEN_PER_GAME]:
        pending = match.status == 'pending'
        if pending and match.expires_at and match.expires_at <= now:
            # The sweep has not closed this invitation yet, but nobody can answer it any more
            continue
        # The member who made the match is on the first side, and a guest always made their own
        created = bool(session) or getattr(match, f'{game.first}_id') == user.pk
        side = BOARD_SERVICES[game.key].player_side(match, user.pk if user else None, session)
        entries.append(
            _entry(
                game.key,
                match,
                mode=match.mode,
                needs_response=pending and not created,
                opponent=public_player(getattr(match, game.second if created else game.first), request),
                status='pending' if pending else 'active',
                # The Games page offers to resume computer games even while the computer is answering.
                your_turn=not pending and (match.mode == 'computer' or _your_turn(game, match, side)),
            )
        )
    return entries


def _connect_five_matches(user, session, now, request):
    """Connect Five keeps an invitation apart from its match, and names the member to move instead of a side."""
    if session:
        matches = ConnectFiveMatch.objects.filter(guest_session=session, status='active')
    else:
        matches = ConnectFiveMatch.objects.filter(Q(player_a=user) | Q(player_b=user), status='active')
    entries = []
    for match in matches.select_related('player_a', 'player_b').order_by('-pk')[:OPEN_PER_GAME]:
        opponent = match.player_b if session or match.player_a_id == user.pk else match.player_a
        entries.append(
            _entry(
                'connect_five',
                match,
                mode=match.mode,
                needs_response=False,
                opponent=public_player(opponent, request),
                status='active',
                your_turn=match.mode == 'computer' or bool(user and match.active_player_id == user.pk),
            )
        )
    if session:
        return entries
    challenges = ConnectFiveChallenge.objects.filter(
        Q(challenger=user) | Q(opponent=user), status='pending', expires_at__gt=now
    )
    for challenge in challenges.select_related('challenger', 'opponent').order_by('-pk')[:OPEN_PER_GAME]:
        received = challenge.opponent_id == user.pk
        entries.append(
            _entry(
                'connect_five',
                challenge,
                mode='human',
                needs_response=received,
                opponent=public_player(challenge.challenger if received else challenge.opponent, request),
                status='pending',
                your_turn=False,
            )
        )
    return entries


def _your_matches(user, session, now, request):
    entries = _connect_five_matches(user, session, now, request)
    for game in BOARD_GAMES:
        if game.key != 'connect_five':
            entries.extend(_board_matches(game, user, session, now, request))
    for table in PokerTable.mine(user, session).select_related('creator')[:OPEN_PER_GAME]:
        invitation = table.viewer is None
        entries.append(
            _entry(
                'texas_holdem',
                table,
                mode='computer' if table.mode == 'computer' else 'human',
                needs_response=invitation,
                opponent=public_player(table.creator, request) if invitation else None,
                status='pending' if invitation or table.status == 'waiting' else 'active',
                your_turn=not invitation and table.viewer == table.hand.get('turn'),
            )
        )
    if user:
        # Only fetch public match metadata. Hands, draw order, and hidden plans remain in the game API.
        for match in (
            HearthfrontMatch.objects.filter(player__user=user, status='active')
            .only('id', 'created_at')
            .order_by('-created_at')[:OPEN_PER_GAME]
        ):
            entries.append(
                {
                    'game': 'hearthfront',
                    'id': str(match.pk),
                    'mode': 'computer',
                    'needs_response': False,
                    'opponent': None,
                    'started_at': match.created_at,
                    'status': 'active',
                    'your_turn': True,
                }
            )
    # What needs the visitor comes first, then the newest
    entries.sort(key=lambda entry: entry['started_at'], reverse=True)
    entries.sort(key=lambda entry: not (entry['needs_response'] or entry['your_turn']))
    return entries


def games_hub(request):
    now = timezone.now()
    public = _public(now)
    user = request.user if request.user.is_authenticated else None
    try:
        session = guest_session(request)
    except AuthenticationFailed:
        # An expired guest session only means there is nothing to resume
        session = None
    open_casino_game = None
    if user:
        open_casino_game = CasinoBet.objects.filter(user=user, status='open').values_list('game', flat=True).first()
    return {
        'latest_wins': _absolute(public['latest_wins'], request),
        'open_casino_game': open_casino_game,
        'plays': public['plays'],
        'top_earners': _absolute(public['top_earners'], request),
        'your_matches': _your_matches(user, session, now, request) if user or session else [],
    }


def _update(game, match, kind, mode, opponent):
    return {
        'game': game,
        'id': match.pk,
        'kind': kind,
        'mode': mode,
        'opponent': opponent,
        'updated_at': match.modified_date,
    }


def _board_updates(game, user, now):
    # Skip board histories and player profiles. The two games with a color choice name their clocks by color.
    fields = [
        'active_side',
        'expires_at',
        'guest_session',
        'mode',
        'modified_date',
        'rematch_of',
        'status',
        'turn_started_at',
        f'{game.first}__username',
        f'{game.second}__username',
    ]
    if game.key in ('chess', 'reversi'):
        fields.extend(('host_side', 'clock_black_ms', 'clock_white_ms'))
    else:
        fields.extend((f'clock_{game.first}_ms', f'clock_{game.second}_ms'))
    if game.key == 'backgammon':
        fields.append('double_offered_by')
    if game.key == 'battleship':
        fields.extend(('phase', 'fleet_host', 'fleet_guest', 'placement_deadline'))

    for match in _open_boards(game, user).only(*fields).order_by():
        created = getattr(match, f'{game.first}_id') == user.pk
        opponent = getattr(match, game.second if created else game.first)
        if match.status == 'pending':
            if created or (match.expires_at and match.expires_at <= now):
                continue
            kind = 'rematch' if match.rematch_of_id else 'invite'
        else:
            side = BOARD_SERVICES[game.key].player_side(match, user.pk)
            if not _your_turn(game, match, side):
                continue
            # Check the running clock without settling a match or waiting for the next background sweep.
            if game.key == 'battleship' and match.phase == 'placing':
                if match.placement_deadline and match.placement_deadline <= now:
                    continue
            elif (
                match.turn_started_at
                and match.turn_started_at + timedelta(milliseconds=getattr(match, f'clock_{side}_ms')) <= now
            ):
                continue
            kind = 'turn'
        yield _update(game.key, match, kind, match.mode, opponent.username if opponent else None)


def _connect_five_updates(user, now):
    matches = (
        ConnectFiveMatch.objects.filter(Q(player_a=user) | Q(player_b=user), status='active', active_player=user)
        .select_related('player_a', 'player_b')
        .only(
            'player_a__username',
            'player_b__username',
            'mode',
            'modified_date',
            'turn_started_at',
            'clock_a_remaining_ms',
            'clock_b_remaining_ms',
        )
    )
    for match in matches.order_by():
        first = match.player_a_id == user.pk
        remaining = match.clock_a_remaining_ms if first else match.clock_b_remaining_ms
        if match.turn_started_at + timedelta(milliseconds=remaining) <= now:
            continue
        opponent = match.player_b if first else match.player_a
        yield _update('connect_five', match, 'turn', match.mode, opponent.username if opponent else None)

    # A rematch stores its creation time in expires_at, but stays open until answered or withdrawn.
    challenges = (
        ConnectFiveChallenge.objects.filter(
            Q(rematch_for__isnull=False) | Q(expires_at__gt=now), opponent=user, status='pending'
        )
        .select_related('challenger')
        .only('challenger__username', 'modified_date', 'rematch_for')
    )
    for challenge in challenges.order_by():
        kind = 'rematch' if challenge.rematch_for_id else 'invite'
        yield _update('connect_five', challenge, kind, 'human', challenge.challenger.username)


def _poker_updates(user, now):
    # The host is the earliest remaining seated member. Only read the turn from the private hand.
    hosts = PokerMember.objects.filter(table=OuterRef('pk'), position__isnull=False, left=False).order_by('pk')
    tables = (
        PokerTable.mine(user, None)
        .only('mode', 'modified_date', 'status', 'deadline')
        .annotate(turn=F('hand__turn'), host=hosts.values('user__username')[:1])
    )
    for table in tables.order_by():
        if table.viewer is None and table.status != PokerTable.Status.PLAYING:
            yield _update('texas_holdem', table, 'invite', 'human', table.host)
        elif (
            table.status == PokerTable.Status.PLAYING
            and table.viewer is not None
            and table.viewer == table.turn
            and (not table.deadline or table.deadline > now)
        ):
            mode = 'computer' if table.mode == 'computer' else 'human'
            yield _update('texas_holdem', table, 'turn', mode, None)


def game_updates(user, now):
    """All actions awaiting this member, independent of the Games page's per-game preview limit."""
    updates = list(_connect_five_updates(user, now))
    for game in BOARD_GAMES:
        if game.key != 'connect_five':
            updates.extend(_board_updates(game, user, now))
    updates.extend(_poker_updates(user, now))
    return updates
