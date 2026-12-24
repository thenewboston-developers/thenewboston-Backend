import secrets
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from thenewboston.game_hub.hub import public_player
from thenewboston.game_rewards.models import GameFund
from thenewboston.game_rewards.services import contribute, pay_collected_coins
from thenewboston.wallets.models import Wallet

from .catalog import COMETS, FIRST_COMET, name_a_sky
from .flight import TICKS_PER_SECOND, InvalidFlight, replay
from .models import CometPurchase, DailySky, Flight, Pilot, SkyResult

GAME = 'cometline'
FIRST_DAY = date(2026, 12, 24)
# The coins a member is paid for in one day, at 1 TNB each. The rest still count toward the score and sparks.
DAILY_COINS = 100
BOARD_SIZE = 10
# A flight that began before midnight may land a little after it
LANDING_TIME = timedelta(minutes=10)
# Nobody lets go on the same ticks this many times in a row twice, but a copied recording does
OPENING_TAPS = 6
# How far a member's flying time may run ahead of the day's own clock
CLOCK_SLACK = timedelta(minutes=2)


class SkyClosed(APIException):
    status_code = 409
    default_detail = 'That sky has set. Today’s sky is up now.'


class PriceChanged(APIException):
    status_code = 409
    default_detail = 'The price of this comet has changed. Check it and try again.'


def _day_starts(day):
    return datetime.combine(day, time.min, tzinfo=UTC)


def todays_sky(now=None):
    today = (now or timezone.now()).astimezone(UTC).date()
    sky = DailySky.objects.filter(date=today).first()
    if sky:
        return sky
    recent = set(DailySky.objects.order_by('-date').values_list('name', flat=True)[:365])
    sky, _ = DailySky.objects.get_or_create(
        date=today, defaults={'name': name_a_sky(recent), 'seed': secrets.randbelow(2**32 - 1) + 1}
    )
    return sky


def _open_sky(day, now):
    today = now.astimezone(UTC).date()
    if day == today:
        return todays_sky(now)
    if day == today - timedelta(days=1) and now < _day_starts(today) + LANDING_TIME:
        sky = DailySky.objects.filter(date=day).first()
        if sky:
            return sky
    raise SkyClosed()


@transaction.atomic
def record_flight(*, user, day, taps, request_id, now=None):
    """Replay a finished flight, keep it, and pay for its coins. Sending the same request again changes nothing."""
    now = now or timezone.now()
    existing = Flight.objects.filter(user=user, request_id=request_id).first()
    if existing:
        return existing
    sky = _open_sky(day, now)
    # The replay needs no locks, so it runs before anything else has to wait for it
    try:
        flown = replay(sky.seed, taps)
    except InvalidFlight as error:
        raise ValidationError(str(error)) from error
    if not flown.stars:
        raise ValidationError('A flight counts once it reaches a star.')

    SkyResult.objects.get_or_create(sky=sky, user=user)
    result = SkyResult.objects.select_for_update().get(sky=sky, user=user)
    existing = Flight.objects.filter(user=user, request_id=request_id).first()
    if existing:
        # The same request was already being recorded while this one waited for the lock
        return existing
    day_so_far = now - _day_starts(sky.date) + CLOCK_SLACK
    if (result.ticks + flown.tick) / TICKS_PER_SECOND > day_so_far.total_seconds():
        raise ValidationError('This flight took longer than the day has lasted.')
    opening = ','.join(map(str, taps[:OPENING_TAPS])) if len(taps) >= OPENING_TAPS else ''
    if opening and sky.flights.filter(opening=opening).exists():
        raise ValidationError('This is a copy of an earlier flight.')

    pilot = Pilot.objects.filter(user=user).first()
    flight = Flight.objects.create(
        best_chain=flown.best_chain,
        coins=flown.coins,
        comet=pilot.comet if pilot else FIRST_COMET,
        end_x=flown.x,
        end_y=flown.y,
        opening=opening,
        request_id=request_id,
        score=flown.score,
        sky=sky,
        stars=flown.stars,
        taps=taps,
        ticks=flown.tick,
        user=user,
    )
    owed = min(flown.coins, DAILY_COINS - result.coins_paid)
    if owed > 0:
        flight.coins_paid = pay_collected_coins(game=GAME, match_id=flight.pk, user_id=user.pk, amount=owed)
        flight.save(update_fields=['coins_paid', 'modified_date'])
    result.coins_paid += flight.coins_paid
    result.flights += 1
    result.ticks += flown.tick
    if flown.score > result.best_score:
        result.best, result.best_score, result.best_at = flight, flown.score, now
    result.save()
    return flight


@transaction.atomic
def buy_comet(*, user, comet, price):
    """Buy a comet and fly it. A member pays for each comet once, however often this is asked."""
    if comet not in COMETS or not COMETS[comet]['price']:
        raise ValidationError('This comet is not for sale.')
    Pilot.objects.get_or_create(user=user)
    # Locking the pilot keeps two taps on the button from paying twice
    pilot = Pilot.objects.select_for_update().get(user=user)
    if not CometPurchase.objects.filter(user=user, comet=comet).exists():
        if price != COMETS[comet]['price']:
            raise PriceChanged()
        try:
            deposit, _ = contribute(user=user, amount=price, request_id=uuid4())
        except ValidationError:
            if Wallet.objects.filter(owner=user, currency__ticker='TNB', balance__gte=price).exists():
                raise
            raise ValidationError(f'You need {price:,} TNB for this comet.') from None
        CometPurchase.objects.create(user=user, comet=comet, price=price, deposit=deposit)
    pilot.comet = comet
    pilot.save()


@transaction.atomic
def fly_comet(*, user, comet):
    if comet != FIRST_COMET and not CometPurchase.objects.filter(user=user, comet=comet).exists():
        raise ValidationError('You do not have this comet yet.')
    Pilot.objects.update_or_create(user=user, defaults={'comet': comet})


def _ranked(results):
    return results.filter(best__isnull=False).select_related('best', 'user').order_by('-best_score', 'best_at', 'pk')


def _entry(result, rank, request):
    """A row of today's leaderboard, with the taps that let the browser fly it again as a ghost."""
    best = result.best
    return {
        'coins': best.coins,
        'comet': best.comet,
        'end': [best.end_x, best.end_y],
        'rank': rank,
        'score': best.score,
        'stars': best.stars,
        'taps': best.taps,
        'user': public_player(result.user, request),
    }


def _ahead(sky, result):
    """Everyone the leaderboard places above this result."""
    return _ranked(sky.results).filter(
        Q(best_score__gt=result.best_score)
        | Q(best_score=result.best_score, best_at__lt=result.best_at)
        | Q(best_score=result.best_score, best_at=result.best_at, pk__lt=result.pk)
    )


def _streak(user, today):
    """How many days in a row the member has flown. A day they have not flown yet only counts once it is over."""
    results = SkyResult.objects.filter(user=user, best__isnull=False).order_by('-sky__date')
    days = list(results.values_list('sky__date', flat=True)[:1000])
    if not days or (today - days[0]).days > 1:
        return 0
    streak = 1
    for later, earlier in zip(days, days[1:], strict=False):
        if (later - earlier).days > 1:
            break
        streak += 1
    return streak


def _yesterdays_winner(sky, request):
    previous = DailySky.objects.filter(date=sky.date - timedelta(days=1)).first()
    winner = _ranked(previous.results).first() if previous else None
    if winner is None:
        return None
    return {'score': winner.best_score, 'sky': previous.name, 'user': public_player(winner.user, request)}


def hangar(user):
    owned = {FIRST_COMET}
    pilot = None
    if user:
        owned.update(CometPurchase.objects.filter(user=user).values_list('comet', flat=True))
        pilot = Pilot.objects.filter(user=user).first()
    return {
        'comets': [{'id': comet, 'owned': comet in owned, **details} for comet, details in COMETS.items()],
        'flying': pilot.comet if pilot else FIRST_COMET,
    }


def today_summary(request, now=None):
    """Everything the game shows about today: the sky, its leaderboard, and the visitor's own day."""
    now = now or timezone.now()
    sky = todays_sky(now)
    user = request.user if request.user.is_authenticated else None
    result = _ranked(sky.results).filter(user=user).first() if user else None
    you = rival = None
    if result:
        ahead = _ahead(sky, result)
        rank = ahead.count() + 1
        above = ahead.reverse().first()
        rival = _entry(above, rank - 1, request) if above else None
        you = {**_entry(result, rank, request), 'flights': result.flights}
    board = [_entry(row, rank, request) for rank, row in enumerate(_ranked(sky.results)[:BOARD_SIZE], 1)]
    best_ever = _ranked(SkyResult.objects.filter(user=user)).first() if user else None
    fund = GameFund.objects.filter(pk=1).first()
    return {
        'board': board,
        'coins': {
            'daily_limit': DAILY_COINS,
            'paid_today': result.coins_paid if result else 0,
            'pool_open': bool(fund and fund.enabled and fund.currency_id and fund.balance),
        },
        'hangar': hangar(user),
        'players': sky.results.filter(best__isnull=False).count(),
        'rival': rival,
        'sky': {
            'date': sky.date,
            'ends_at': _day_starts(sky.date + timedelta(days=1)),
            'name': sky.name,
            'number': (sky.date - FIRST_DAY).days + 1,
            'seed': sky.seed,
        },
        'winner_yesterday': _yesterdays_winner(sky, request),
        'you': you,
        'your_best_ever': best_ever.best_score if best_ever else None,
        'your_streak': _streak(user, sky.date) if user else 0,
    }


def records(request):
    """The best flight of each member in any sky so far."""
    best = (
        SkyResult.objects.filter(best__isnull=False)
        .order_by('user_id', '-best_score', 'best_at', 'pk')
        .distinct('user')
    )
    rows = SkyResult.objects.filter(pk__in=best.values('pk')).select_related('best', 'sky', 'user')
    return [
        {
            'date': row.sky.date,
            'rank': rank,
            'score': row.best_score,
            'sky': row.sky.name,
            'stars': row.best.stars,
            'user': public_player(row.user, request),
        }
        for rank, row in enumerate(rows.order_by('-best_score', 'best_at', 'pk')[:BOARD_SIZE], 1)
    ]
