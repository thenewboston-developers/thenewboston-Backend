"""Private rating history. Each point is the last result in a pool on a UTC day."""

from datetime import UTC

from django.db.models import Count, F, Max, Q, Window
from django.db.models.functions import RowNumber, TruncDate
from django.utils import timezone

from .models import INITIAL_RATING, ChessRatingEvent, RatingPool
from .puzzle_bank import PUZZLES

DAILY_GOAL = 5
RECENT_LIMIT = 12


def training_stats(user):
    # Only first attempts are rated, so this sequence is bounded by the size of the puzzle bank.
    scores = ChessRatingEvent.objects.none()
    if user.is_authenticated:
        scores = ChessRatingEvent.objects.filter(user=user, pool=RatingPool.PUZZLES).order_by('pk')
    today = timezone.now().date()
    best = streak = solved_today = 0
    for result, date in scores.values_list('result', 'created_date'):
        if result == 'win':
            streak += 1
            best = max(best, streak)
            solved_today += date.date() == today
        else:
            streak = 0
    return {'streak': streak, 'best_streak': best, 'solved_today': solved_today, 'daily_goal': DAILY_GOAL}


def _recent_results(events, user):
    # Bound each pool independently so a long puzzle session never pushes the last game out of view.
    recent = events.annotate(number=Window(RowNumber(), partition_by='pool', order_by=F('id').desc())).filter(
        number__lte=RECENT_LIMIT
    )
    for row in recent.order_by('-pk').values(
        'pool',
        'created_date',
        'before',
        'after',
        'result',
        'opponent_rating',
        'match_id',
        'puzzle_id',
        'match__host_id',
        'match__host__username',
        'match__guest__username',
    ):
        if row['match_id']:
            opponent = (
                row['match__guest__username'] if row['match__host_id'] == user.pk else row['match__host__username']
            )
        else:
            puzzle = PUZZLES.get(row['puzzle_id'])
            opponent = puzzle.theme if puzzle else 'Puzzle'
        yield (
            row['pool'],
            {
                'date': row['created_date'],
                'rating': row['after'],
                'delta': row['after'] - row['before'],
                'result': row['result'],
                'opponent': opponent,
                'opponent_rating': row['opponent_rating'],
                'match_id': row['match_id'],
            },
        )


def progress_for(user):
    events = ChessRatingEvent.objects.filter(user=user)
    pools = {
        pool: {
            'rating': INITIAL_RATING,
            'peak': INITIAL_RATING,
            'games': 0,
            'wins': 0,
            'draws': 0,
            'losses': 0,
            'history': [],
            'recent': [],
        }
        for pool in RatingPool.values
    }
    for rating in user.chess_ratings.all():
        pools[rating.pool].update(rating=rating.rating, peak=rating.peak, games=rating.games)
    counts = events.values('pool').annotate(
        wins=Count('pk', filter=Q(result='win')),
        draws=Count('pk', filter=Q(result='draw')),
        losses=Count('pk', filter=Q(result='loss')),
    )
    for row in counts:
        pools[row.pop('pool')].update(row)
    closing_ids = (
        events.values('pool', day=TruncDate('created_date', tzinfo=UTC)).annotate(last_id=Max('id')).values('last_id')
    )
    for pool, date, rating in (
        events.filter(pk__in=closing_ids).order_by('pk').values_list('pool', 'created_date', 'after')
    ):
        pools[pool]['history'].append({'date': date, 'rating': rating})
    for pool, result in _recent_results(events, user):
        pools[pool]['recent'].append(result)
    return {'pools': pools, 'training': training_stats(user)}
