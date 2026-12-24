import logging
from datetime import UTC, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from thenewboston.game_rewards import services as rewards
from thenewboston.game_rewards.models import GameFund, GameRewardDecision

from .models import StartrailDailyReward, StartrailResult
from .rules import RULES_VERSION, TOTAL_STARS

logger = logging.getLogger(__name__)


def empty_reward(status='not_eligible'):
    return {'status': status, 'amount': 0, 'currency': 'TNB', 'already_claimed': False}


def reward_summary(user, day, best=None):
    fund = GameFund.objects.select_related('currency').filter(pk=1).first() if day else None
    available = bool(
        fund
        and fund.enabled
        and fund.currency_id
        and fund.currency.ticker == 'TNB'
        and fund.balance >= rewards.REWARD_AMOUNT
    )
    claimed = False
    can_claim = False
    if day and user.is_authenticated:
        claim = StartrailDailyReward.objects.filter(user=user, date=day).first()
        claimed = bool(
            claim and GameRewardDecision.objects.filter(game='startrail', match_id=claim.pk, status='paid').exists()
        )
        today = timezone.now().astimezone(UTC).date()
        # A previous rules version can establish eligibility for the same day.
        perfect = (
            bool(best and best['stars'] == TOTAL_STARS)
            or StartrailResult.objects.filter(user=user, date=day, stars=TOTAL_STARS).exists()
        )
        can_claim = not claimed and perfect and today - timedelta(days=1) <= day <= today
    return {
        'amount': rewards.REWARD_AMOUNT,
        'currency': 'TNB',
        'available': available,
        'claimed': claimed,
        'can_claim': can_claim,
    }


def _claim_reward(user, day):
    """Only payout errors are recoverable; callers persist scores before this savepoint."""
    try:
        with transaction.atomic():
            best = StartrailResult.objects.filter(user=user, date=day, stars=TOTAL_STARS).order_by('id').first()
            if best is None:
                return empty_reward()
            claim, _ = StartrailDailyReward.objects.get_or_create(user=user, date=day, defaults={'result': best})
            return rewards.settle_startrail_reward(claim)
    except Exception:
        logger.exception('Could not settle Startrail reward for user %s on %s', user.pk, day)
        return empty_reward('retry')


@transaction.atomic
def claim_reward(user, day):
    # NO KEY UPDATE still serializes this user's writes, while allowing another
    # game's fund-held wallet creation to take its foreign-key KEY SHARE lock.
    get_user_model().objects.select_for_update(no_key=True).only('pk').get(pk=user.pk)
    return {'reward': _claim_reward(user, day), 'personal_best': personal_best(user, day)}


def personal_best(user, day):
    if not user.is_authenticated:
        return None
    return (
        StartrailResult.objects.filter(user=user, date=day, rules_version=RULES_VERSION)
        .values('stars', 'moves')
        .first()
    )


@transaction.atomic
def save_result(user, day, path, score):
    # Lock an existing row even on the member's first submission. Locking only an
    # absent score row would permit concurrent initial requests to race.
    get_user_model().objects.select_for_update(no_key=True).only('pk').get(pk=user.pk)
    best, created = StartrailResult.objects.get_or_create(
        user=user,
        date=day,
        rules_version=RULES_VERSION,
        defaults={**score, 'path': path},
    )
    improved = created or (-score['stars'], score['moves']) < (-best.stars, best.moves)
    if improved and not created:
        best.stars = score['stars']
        best.moves = score['moves']
        best.path = path
        best.save(update_fields=['stars', 'moves', 'path', 'modified_date'])
    return {
        'result': score,
        'personal_best': {'stars': best.stars, 'moves': best.moves},
        'improved': improved,
        'reward': _claim_reward(user, day),
    }
