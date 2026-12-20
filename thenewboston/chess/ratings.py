"""Elo pools for human games and first attempts at puzzles."""

from django.db import transaction

from .models import ChessRating, ChessRatingEvent, RatingPool

PROVISIONAL_GAMES = 10
SCORES = {'win': 1, 'draw': 0.5, 'loss': 0}


def match_pool(seconds):
    if seconds < 480:
        return RatingPool.BLITZ
    if seconds < 1500:
        return RatingPool.RAPID
    return RatingPool.CLASSICAL


def _locked_rating(user_id, pool):
    # The unique constraint also serializes two first results arriving together.
    rating, _ = ChessRating.objects.select_for_update().get_or_create(user_id=user_id, pool=pool)
    return rating


def _record(player, opponent_rating, result, *, match=None, puzzle_id=None):
    before = player.rating
    expected = 1 / (1 + 10 ** ((opponent_rating - before) / 400))
    k = 48 if player.games < PROVISIONAL_GAMES else 24
    player.rating = max(100, before + round(k * (SCORES[result] - expected)))
    player.peak = max(player.peak, player.rating)
    player.games += 1
    player.save()
    return ChessRatingEvent.objects.create(
        user_id=player.user_id,
        pool=player.pool,
        match=match,
        puzzle_id=puzzle_id,
        result=result,
        opponent_rating=opponent_rating,
        before=before,
        after=player.rating,
    )


def rate_match(match):
    """Called once inside the settlement transaction, with the match row locked."""
    pool = match_pool(match.time_limit_seconds)
    # Acquire both locks in player order even for simultaneous games with colors/hosts reversed.
    players = {user_id: _locked_rating(user_id, pool) for user_id in sorted([match.host_id, match.guest_id])}
    host, guest = players[match.host_id], players[match.guest_id]
    host_before = host.rating
    if match.winner is None:
        host_result = guest_result = 'draw'
    elif match.winner == match.host_side:
        host_result, guest_result = 'win', 'loss'
    else:
        host_result, guest_result = 'loss', 'win'
    _record(host, guest.rating, host_result, match=match)
    _record(guest, host_before, guest_result, match=match)


@transaction.atomic
def rate_puzzle(user, puzzle_id, difficulty, solved):
    """An assisted solution or a retry cannot overwrite the original outcome."""
    player = _locked_rating(user.pk, RatingPool.PUZZLES)
    previous = ChessRatingEvent.objects.filter(user=user, puzzle_id=puzzle_id).first()
    if previous:
        return previous
    return _record(player, difficulty, 'win' if solved else 'loss', puzzle_id=puzzle_id)
