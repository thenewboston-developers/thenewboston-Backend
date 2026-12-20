"""Server-side puzzle selection, validation and replay."""

from secrets import choice

from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from thenewboston.general.guest_games import lock_match_owner, match_owner

from .models import INITIAL_RATING, ChessPuzzleAttempt, ChessRating, ChessRatingEvent, RatingPool
from .progress import training_stats
from .puzzle_bank import PUZZLES
from .ratings import rate_puzzle
from .rules import apply_move, in_check, legal_moves
from .services import StateConflict


def _rating(user):
    return (
        ChessRating.objects.filter(user=user, pool=RatingPool.PUZZLES).values_list('rating', flat=True).first()
        or INITIAL_RATING
    )


def _choose(user, owner, previous):
    if not user.is_authenticated:
        # Guests practice from a broad range of approachable positions, without a rating record.
        options = [key for key, puzzle in PUZZLES.items() if puzzle.rating <= 1300 and key != previous]
        return ChessPuzzleAttempt.objects.create(**owner, puzzle_id=choice(options), rated=False)
    rating = _rating(user)
    seen = set(ChessRatingEvent.objects.filter(user=user, pool=RatingPool.PUZZLES).values_list('puzzle_id', flat=True))
    available = PUZZLES.keys() - seen
    # Continue offering practice when all first attempts are used up. No repeat can award points.
    candidates = available or (PUZZLES.keys() - {previous}) or PUZZLES.keys()
    closest = sorted(candidates, key=lambda key: abs(PUZZLES[key].rating - rating))[:20]
    return ChessPuzzleAttempt.objects.create(user=user, puzzle_id=choice(closest), rated=bool(available))


def _positions(puzzle, through):
    position = puzzle.position
    move = san = None
    for index in range(through + 1):
        if index:
            move = puzzle.line[index - 1]
            position, san = apply_move(position, move)
        yield {
            'board': position['board'],
            'check': position['turn'] if in_check(position) else None,
            'legal_moves': legal_moves(position) if index % 2 == 0 else [],
            'move': move,
            'san': san,
        }


def _response(user, attempt):
    puzzle = PUZZLES[attempt.puzzle_id]
    done = attempt.status != 'active'
    # Build the entire annotated line only when the rated decision is final.
    positions = list(_positions(puzzle, len(puzzle.line) if done else attempt.ply))
    delta = None
    if done and attempt.rated:
        delta = ChessRatingEvent.objects.get(user=user, puzzle_id=attempt.puzzle_id).delta
    return {
        'id': attempt.pk,
        'ply': attempt.ply,
        'rated': attempt.rated,
        'status': attempt.status,
        'side': puzzle.position['turn'],
        'goal': puzzle.goal,
        'theme': puzzle.theme if done else '',
        'difficulty': puzzle.rating,
        'position': positions[attempt.ply],
        'solution': positions if done else None,
        'rating': _rating(user) if user.is_authenticated else INITIAL_RATING,
        'delta': delta,
        'training': training_stats(user),
    }


@transaction.atomic
def open_puzzle(user, session, advance):
    # Concurrent first opens must get the same puzzle, even before a board exists to lock.
    owner = match_owner(user, session, 'user')
    lock_match_owner(user, session)
    attempt = ChessPuzzleAttempt.objects.select_for_update().filter(**owner).first()
    if not attempt or attempt.puzzle_id not in PUZZLES or (advance and attempt.status != 'active'):
        previous = attempt.puzzle_id if attempt else None
        if attempt:
            attempt.delete()
        attempt = _choose(user, owner, previous)
    return _response(user, attempt)


@transaction.atomic
def play_puzzle(user, session, attempt_id, ply, move):
    owner = match_owner(user, session, 'user')
    attempt = ChessPuzzleAttempt.objects.select_for_update().filter(**owner, pk=attempt_id).first()
    if not attempt or attempt.puzzle_id not in PUZZLES:
        raise NotFound('This puzzle is no longer available.')
    if attempt.status != 'active':
        return _response(user, attempt)
    if attempt.ply != ply:
        raise StateConflict('The position changed. Reload your puzzle.')
    puzzle = PUZZLES[attempt.puzzle_id]
    if move == puzzle.line[ply]:
        if ply + 1 == len(puzzle.line):
            attempt.ply += 1
            attempt.status = 'solved'
        else:
            # The computer plays its forced reply. The next decision belongs to the solver.
            attempt.ply += 2
    else:
        if move != 'reveal' and move not in list(_positions(puzzle, ply))[-1]['legal_moves']:
            raise ValidationError({'move': 'Choose a legal move.'})
        attempt.status = 'missed'
    if attempt.rated and attempt.status != 'active':
        rate_puzzle(user, attempt.puzzle_id, puzzle.rating, attempt.status == 'solved')
    attempt.save()
    return _response(user, attempt)
