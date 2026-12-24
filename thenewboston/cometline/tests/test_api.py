import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from thenewboston.cometline import services
from thenewboston.cometline.models import CometPurchase, DailySky, Flight, SkyResult
from thenewboston.game_rewards.models import GameFund, GameRewardDecision
from thenewboston.game_rewards.services import contribute
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db

FLIGHTS = json.loads((Path(__file__).parent / 'flights.json').read_text())
# Every flight below is flown in this sky unless a test makes its own: noon leaves half a day of flying time
NOON = datetime(2027, 3, 10, 12, tzinfo=UTC)
LONG = max(FLIGHTS, key=lambda flown: flown['coins'])
SHORT = next(flown for flown in FLIGHTS if flown['stars'] == 9)


@pytest.fixture(autouse=True)
def noon():
    with patch.object(timezone, 'now', return_value=NOON):
        yield


def sky_for(flown, day=NOON):
    """The day's sky, grown from the seed this recorded flight was flown in."""
    sky, _ = DailySky.objects.update_or_create(
        date=day.date(), defaults={'name': f'The Paper Fox {day.date()}', 'seed': flown['seed']}
    )
    return sky


def fly(user, flown, *, taps=None, request_id=None, now=NOON):
    return services.record_flight(
        user=user, day=now.date(), taps=taps or flown['taps'], request_id=request_id or uuid4(), now=now
    )


def fly_again(user, flown, **options):
    """Fly a recording that was flown before, as if it were a new flight. The copy check would refuse it."""
    Flight.objects.update(opening='')
    return fly(user, flown, **options)


def client(user=None):
    api = APIClient()
    if user:
        api.force_authenticate(user)
    return api


def today(user=None):
    response = client(user).get('/api/cometline/today')
    assert response.status_code == 200, response.data
    return response.data


def fund(user, amount):
    contribute(user=user, amount=amount, request_id=uuid4())


def check_fund():
    reward_fund = GameFund.objects.get(pk=1)
    paid = sum(GameRewardDecision.objects.filter(status='paid').values_list('amount', flat=True))
    assert reward_fund.total_paid == paid
    assert reward_fund.balance == reward_fund.total_deposited - paid


def test_everybody_gets_the_same_sky_until_midnight():
    first = today()
    assert first['sky']['date'] == NOON.date()
    assert first['sky']['ends_at'] == datetime(2027, 3, 11, tzinfo=UTC)
    assert first['sky']['number'] == (NOON.date() - services.FIRST_DAY).days + 1
    assert first['sky']['name'].startswith('The ')
    assert 0 < first['sky']['seed'] < 2**32
    assert today()['sky'] == first['sky']
    assert first['board'] == [] and first['players'] == 0 and first['you'] is None and first['your_streak'] == 0
    # Nobody has put anything in the fund, so the game must not promise TNB
    assert first['coins'] == {'daily_limit': 100, 'paid_today': 0, 'pool_open': False}

    with patch.object(timezone, 'now', return_value=NOON + timedelta(days=1)):
        assert today()['sky']['seed'] != first['sky']['seed']


def test_a_flight_is_scored_by_the_server_and_pays_for_its_coins(bucky, dmitry_tnb_wallet):
    fund(dmitry_tnb_wallet.owner, 500)
    sky_for(LONG)
    body = {'request_id': str(uuid4()), 'score': 999999, 'sky': str(NOON.date()), 'taps': LONG['taps']}
    response = client(bucky).post('/api/cometline/flights', body, format='json')
    assert response.status_code == 201, response.data
    assert (response.data['score'], response.data['stars'], response.data['coins']) == (
        LONG['score'],
        LONG['stars'],
        LONG['coins'],
    )
    assert response.data['coins_paid'] == LONG['coins']
    assert response.data['today']['coins'] == {'daily_limit': 100, 'paid_today': LONG['coins'], 'pool_open': True}
    you = response.data['today']['you']
    assert (you['rank'], you['score'], you['flights'], you['taps']) == (1, LONG['score'], 1, LONG['taps'])
    assert you['end'] == [LONG['x'], LONG['y']]
    assert Wallet.objects.get(owner=bucky).balance == LONG['coins']
    check_fund()

    # The answer got lost and the browser asks again: nothing is counted or paid twice
    again = client(bucky).post('/api/cometline/flights', body, format='json')
    assert again.status_code == 201
    assert again.data['coins_paid'] == LONG['coins']
    assert Flight.objects.count() == 1
    assert Wallet.objects.get(owner=bucky).balance == LONG['coins']


def test_only_the_first_hundred_coins_of_a_day_are_paid(bucky, dmitry_tnb_wallet):
    fund(dmitry_tnb_wallet.owner, 1000)
    sky_for(LONG)
    paid = [fly_again(bucky, LONG).coins_paid for _ in range(3)]
    assert paid == [LONG['coins'], 100 - LONG['coins'], 0]
    assert Wallet.objects.get(owner=bucky).balance == 100
    # A new day pays again
    tomorrow = NOON + timedelta(days=1)
    sky_for(LONG, tomorrow)
    assert fly(bucky, LONG, now=tomorrow).coins_paid == LONG['coins']
    check_fund()


def test_an_empty_or_paused_fund_pays_what_it_can_and_never_blocks_a_flight(bucky, dmitry_tnb_wallet):
    sky_for(LONG)
    flight = fly_again(bucky, LONG)
    assert (flight.score, flight.coins_paid) == (LONG['score'], 0)
    assert GameRewardDecision.objects.get(match_id=flight.pk).status == 'fund_empty'

    fund(dmitry_tnb_wallet.owner, 30)
    assert fly_again(bucky, LONG).coins_paid == 30
    fund(dmitry_tnb_wallet.owner, 30)
    GameFund.objects.update(enabled=False)
    assert fly_again(bucky, LONG).coins_paid == 0
    assert today(bucky)['coins'] == {'daily_limit': 100, 'paid_today': 30, 'pool_open': False}
    check_fund()


def test_the_leaderboard_keeps_each_players_best_and_the_first_of_a_tie_leads(bucky, dmitry):
    sky_for(LONG)
    # Letting go twice leaves a much shorter flight
    fly(bucky, LONG, taps=LONG['taps'][:3])
    data = today(bucky)
    assert (data['you']['rank'], data['rival'], data['your_best_ever']) == (1, None, data['you']['score'])

    fly_again(dmitry, LONG, now=NOON + timedelta(minutes=1))
    fly_again(bucky, LONG, now=NOON + timedelta(minutes=2))
    fly_again(bucky, LONG, taps=LONG['taps'][:3], now=NOON + timedelta(minutes=3))
    data = today(bucky)
    assert [(row['rank'], row['user']['username'], row['score']) for row in data['board']] == [
        (1, 'dmitry', LONG['score']),
        (2, 'bucky', LONG['score']),
    ]
    assert data['players'] == 2
    assert (data['you']['rank'], data['you']['score'], data['you']['flights']) == (2, LONG['score'], 3)
    assert (data['rival']['rank'], data['rival']['user']['username']) == (1, 'dmitry')
    # Their recorded taps let the browser fly their ghost
    ghost = services.replay(data['sky']['seed'], data['rival']['taps'])
    assert [ghost.x, ghost.y] == data['rival']['end']
    assert today()['you'] is None


def test_records_hold_one_best_flight_for_each_member(bucky, dmitry):
    for days, user, flown in ((0, bucky, SHORT), (1, bucky, LONG), (2, dmitry, SHORT)):
        now = NOON + timedelta(days=days)
        sky_for(flown, now)
        fly(user, flown, now=now)
    rows = client().get('/api/cometline/records').data
    assert [(row['rank'], row['user']['username'], row['score']) for row in rows] == [
        (1, 'bucky', LONG['score']),
        (2, 'dmitry', SHORT['score']),
    ]
    assert rows[0]['date'] == (NOON + timedelta(days=1)).date()
    with patch.object(timezone, 'now', return_value=NOON + timedelta(days=2)):
        data = today(bucky)
    assert data['your_best_ever'] == LONG['score']
    assert data['winner_yesterday']['score'] == LONG['score']
    assert data['winner_yesterday']['user']['username'] == 'bucky'


def test_a_streak_survives_until_the_day_after_the_last_flight_is_over(bucky):
    for days in (0, 2, 3, 4):
        now = NOON + timedelta(days=days)
        sky_for(SHORT, now)
        fly(bucky, SHORT, now=now)
    for days, streak in ((4, 3), (5, 3), (6, 0)):
        with patch.object(timezone, 'now', return_value=NOON + timedelta(days=days)):
            assert today(bucky)['your_streak'] == streak


def test_a_flight_that_lands_just_after_midnight_still_counts_for_its_own_sky(bucky):
    sky = sky_for(SHORT)
    midnight = datetime(2027, 3, 11, tzinfo=UTC)
    options = {'user': bucky, 'day': sky.date, 'taps': SHORT['taps']}
    flight = services.record_flight(**options, request_id=uuid4(), now=midnight + timedelta(minutes=9))
    assert flight.sky == sky
    for now in (midnight + timedelta(minutes=10), midnight + timedelta(days=2)):
        with pytest.raises(services.SkyClosed):
            services.record_flight(**options, request_id=uuid4(), now=now)
    # Nor can anyone fly a sky that has not risen yet
    with pytest.raises(services.SkyClosed):
        services.record_flight(**{**options, 'day': sky.date + timedelta(days=1)}, request_id=uuid4(), now=NOON)


def test_flights_nobody_flew_are_refused(bucky, dmitry):
    sky_for(LONG)
    fly(bucky, LONG)
    # Another member's recording is public, because it is what their ghost flies
    for user in (bucky, dmitry):
        with pytest.raises(ValidationError, match='copy of an earlier flight'):
            fly(user, LONG)
    with pytest.raises(ValidationError, match='once it reaches a star'):
        # Straight down, away from every star
        fly(
            dmitry, LONG, taps=next([wait] for wait in range(1, 200) if not services.replay(LONG['seed'], [wait]).stars)
        )
    with pytest.raises(ValidationError, match='needs a spark'):
        fly(dmitry, LONG, taps=[40, 1])
    assert not SkyResult.objects.filter(user=dmitry).exists()


def test_nobody_can_fly_for_longer_than_the_day_has_lasted(bucky):
    sky_for(LONG)
    early = datetime(2027, 3, 10, 0, 0, 1, tzinfo=UTC)
    # The long flight takes under two minutes, and the clock allows for two extra
    fly_again(bucky, LONG, now=early)
    with pytest.raises(ValidationError, match='longer than the day'):
        fly_again(bucky, LONG, now=early)
    assert fly_again(bucky, LONG, now=early + timedelta(minutes=5)).score == LONG['score']


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'taps': []},
        {'taps': [-1]},
        {'taps': [1.5]},
        {'taps': ['a']},
        {'taps': [40] * 4001},
        {'request_id': 'x'},
        {'sky': 'today'},
    ],
)
def test_malformed_flights_are_refused(bucky, body):
    sky_for(SHORT)
    whole = {'request_id': str(uuid4()), 'sky': str(NOON.date()), 'taps': SHORT['taps']}
    response = client(bucky).post('/api/cometline/flights', {**whole, **body} if body else {}, format='json')
    assert response.status_code == 400
    assert not Flight.objects.exists()


def test_visitors_can_look_but_need_an_account_to_keep_anything():
    today()
    api = client()
    assert api.get('/api/cometline/records').data == []
    assert api.post('/api/cometline/flights', {}, format='json').status_code == 401
    assert api.post('/api/cometline/comets', {}, format='json').status_code == 401
    assert api.put('/api/cometline/comets', {}, format='json').status_code == 401


def test_a_comet_is_paid_for_once_and_its_price_goes_to_the_fund(bucky_tnb_wallet):
    bucky = bucky_tnb_wallet.owner
    api = client(bucky)
    response = api.post('/api/cometline/comets', {'comet': 'tidewater', 'price': 250}, format='json')
    assert response.status_code == 201, response.data
    assert response.data['flying'] == 'tidewater'
    assert [comet['id'] for comet in response.data['comets'] if comet['owned']] == ['first_light', 'tidewater']
    assert Wallet.objects.get(owner=bucky).balance == 750
    assert GameFund.objects.get(pk=1).balance == 250

    # Buying it again only puts it back on
    assert api.put('/api/cometline/comets', {'comet': 'first_light'}, format='json').data['flying'] == 'first_light'
    assert (
        api.post('/api/cometline/comets', {'comet': 'tidewater', 'price': 250}, format='json').data['flying']
        == 'tidewater'
    )
    assert Wallet.objects.get(owner=bucky).balance == 750
    assert CometPurchase.objects.count() == 1
    check_fund()

    # The comet they fly is the one others see on the leaderboard
    sky_for(SHORT)
    fly(bucky, SHORT)
    assert today()['board'][0]['comet'] == 'tidewater'


@pytest.mark.parametrize(
    'comet, price, status, message',
    [
        ('prism', 2500, 400, 'You need 2,500 TNB for this comet.'),
        ('ember', 1, 409, 'The price of this comet has changed'),
        ('first_light', 1, 400, 'not for sale'),
        ('death_star', 1, 400, 'not a valid choice'),
    ],
)
def test_a_comet_that_cannot_be_bought_costs_nothing(bucky_tnb_wallet, comet, price, status, message):
    api = client(bucky_tnb_wallet.owner)
    response = api.post('/api/cometline/comets', {'comet': comet, 'price': price}, format='json')
    assert response.status_code == status
    assert message in json.dumps(response.data)
    assert Wallet.objects.get(pk=bucky_tnb_wallet.pk).balance == 1000
    assert not CometPurchase.objects.exists()


def test_nobody_flies_a_comet_they_do_not_own(bucky):
    response = client(bucky).put('/api/cometline/comets', {'comet': 'prism'}, format='json')
    assert response.status_code == 400
    assert today(bucky)['hangar']['flying'] == 'first_light'
