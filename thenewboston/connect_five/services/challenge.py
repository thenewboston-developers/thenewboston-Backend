"""Shared challenge and match creation for direct challenges and single-use game links."""

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.currencies.models import Currency

from .elo import get_or_create_stats
from .escrow import create_escrow, get_default_currency
from .streaming import stream_challenge_update, stream_match_update
from ..constants import TIME_LIMIT_CHOICES
from ..enums import ChallengeStatus, MatchEventType, MatchStatus
from ..exceptions import ConflictError
from ..models import ConnectFiveChallenge, ConnectFiveMatch, ConnectFiveMatchEvent, ConnectFiveMatchPlayer


def create_challenge(*, challenger, opponent, currency, stake_amount, max_spend_amount, time_limit_seconds):
    if time_limit_seconds not in TIME_LIMIT_CHOICES:
        raise ConflictError({'detail': 'Invalid time limit.'})
    challenge = ConnectFiveChallenge.objects.create(
        challenger=challenger,
        opponent=opponent,
        currency=currency,
        stake_amount=stake_amount,
        max_spend_amount=max_spend_amount,
        time_limit_seconds=time_limit_seconds,
        status=ChallengeStatus.PENDING,
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    return challenge, create_escrow(challenge=challenge)


@transaction.atomic
def start_invite_match(*, host, opponent, request, time_limit_seconds):
    """The invite is already locked and claimed, so there is no pending challenge to notify or fund."""
    if request.user.pk != opponent.pk or host.pk == opponent.pk:
        raise PermissionDenied('Only another player can accept this invitation.')
    try:
        currency = get_default_currency()
    except Currency.DoesNotExist as error:
        raise ValidationError({'detail': 'TNB is not configured yet.'}) from error
    challenge, escrow = create_challenge(
        challenger=host,
        opponent=opponent,
        currency=currency,
        stake_amount=0,
        max_spend_amount=0,
        time_limit_seconds=time_limit_seconds,
    )
    match = start_match(challenge=challenge, escrow=escrow)

    # Only announce the accepted match once the invite is consumed. Broadcast no viewer-specific side.
    transaction.on_commit(lambda: stream_challenge_update(challenge=challenge), robust=True)
    transaction.on_commit(lambda: stream_match_update(match=match), robust=True)
    return match


def start_match(*, challenge, escrow):
    """Start an accepted challenge after validating both players and handling any stakes."""
    player_a, player_b = _get_player_sides(challenge=challenge)
    match = ConnectFiveMatch.objects.create(
        challenge=challenge,
        player_a=player_a,
        player_b=player_b,
        active_player=challenge.opponent,
        clock_a_remaining_ms=challenge.time_limit_seconds * 1000,
        clock_b_remaining_ms=challenge.time_limit_seconds * 1000,
        prize_pool_total=escrow.total,
        max_spend_amount=challenge.max_spend_amount,
        time_limit_seconds=challenge.time_limit_seconds,
    )
    ConnectFiveMatchPlayer.objects.create(match=match, user=challenge.challenger)
    ConnectFiveMatchPlayer.objects.create(match=match, user=challenge.opponent)
    get_or_create_stats(user=challenge.challenger, for_update=True)
    get_or_create_stats(user=challenge.opponent, for_update=True)

    challenge.status = ChallengeStatus.ACCEPTED
    challenge.accepted_at = timezone.now()
    challenge.save(update_fields=['accepted_at', 'status', 'modified_date'])

    ConnectFiveMatchEvent.objects.create(
        match=match,
        actor=challenge.opponent,
        event_type=MatchEventType.CHALLENGE_ACCEPTED,
        payload={'challenge_id': challenge.id},
    )
    return match


def _get_player_sides(*, challenge):
    latest_match = (
        ConnectFiveMatch.objects.filter(
            Q(player_a=challenge.challenger, player_b=challenge.opponent)
            | Q(player_a=challenge.opponent, player_b=challenge.challenger),
            status__in={
                MatchStatus.FINISHED_CONNECT5,
                MatchStatus.FINISHED_FULL_BOARD,
                MatchStatus.FINISHED_RESIGN,
                MatchStatus.FINISHED_TIMEOUT,
            },
        )
        .order_by('-finished_at', '-created_date')
        .first()
    )
    if latest_match:
        return latest_match.player_b, latest_match.player_a
    return challenge.challenger, challenge.opponent
