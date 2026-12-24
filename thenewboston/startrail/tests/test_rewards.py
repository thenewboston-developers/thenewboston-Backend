from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from freezegun import freeze_time

from thenewboston.game_hub.hub import _latest_wins
from thenewboston.game_rewards import services as rewards
from thenewboston.game_rewards.models import GameFund, GameRewardDecision
from thenewboston.startrail import services
from thenewboston.startrail.models import StartrailDailyReward, StartrailResult
from thenewboston.startrail.rules import BoardRandom, _solution, daily_seed
from thenewboston.users.gaming import gaming_overview
from thenewboston.wallets.models import Wallet

from .test_api import BOARD, client_for, submit
from .test_rules import DAY, FULL_PATH, SHORT_PATH

pytestmark = pytest.mark.django_db
CLAIM = '/api/startrail/reward'


@pytest.fixture(autouse=True)
def reward_environment(monkeypatch):
    cache.clear()
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    with freeze_time('2026-12-24 14:00:00+00:00'):
        yield
    cache.clear()


def claim(client, day=DAY, **extra):
    return client.post(CLAIM, {'date': day.isoformat(), **extra}, format='json')


def donate(wallet, amount=250):
    return rewards.contribute(user=wallet.owner, amount=amount, request_id=uuid4())


def assert_fund_conserved(balance, deposited, paid):
    fund = GameFund.objects.get()
    assert (fund.balance, fund.total_deposited, fund.total_paid) == (balance, deposited, paid)
    assert fund.balance + fund.total_paid == fund.total_deposited


def test_perfect_daily_pays_existing_amount_once_and_reports_retries(bucky_tnb_wallet, dmitry_tnb_wallet):
    donate(bucky_tnb_wallet)
    client = client_for(dmitry_tnb_wallet.owner)
    first = submit(client)
    assert first.status_code == 200
    assert first.data['reward'] == {'status': 'paid', 'amount': 100, 'currency': 'TNB', 'already_claimed': False}
    for response in (submit(client), claim(client)):
        assert response.status_code == 200
        assert response.data['reward'] == {'status': 'paid', 'amount': 100, 'currency': 'TNB', 'already_claimed': True}
    assert GameRewardDecision.objects.count() == StartrailDailyReward.objects.count() == 1
    assert_fund_conserved(150, 250, 100)
    bucky_tnb_wallet.refresh_from_db()
    dmitry_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance + dmitry_tnb_wallet.balance + 150 == 2000
    assert dmitry_tnb_wallet.balance == 1100
    assert client.get(BOARD).data['reward'] == {
        'amount': 100,
        'currency': 'TNB',
        'available': True,
        'claimed': True,
        'can_claim': False,
    }


def test_partial_completion_does_not_pay_or_block_a_later_perfect_result(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 100)
    client = client_for(dmitry)
    assert submit(client, SHORT_PATH).data['reward']['status'] == 'not_eligible'
    assert claim(client).data['reward']['status'] == 'not_eligible'
    assert StartrailDailyReward.objects.count() == GameRewardDecision.objects.count() == 0
    assert submit(client).data['reward']['status'] == 'paid'
    assert_fund_conserved(0, 100, 100)
    wallet = Wallet.objects.get(owner=dmitry, currency=bucky_tnb_wallet.currency)
    assert wallet.balance == 100
    assert wallet.deposit_account_number and wallet.deposit_signing_key


def test_empty_fund_preserves_score_and_refill_can_be_claimed_explicitly(bucky_tnb_wallet, dmitry):
    client = client_for(dmitry)
    result = submit(client)
    assert result.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert result.data['reward']['status'] == 'fund_empty'
    before = client.get(BOARD).data['reward']
    assert before['can_claim'] and not before['available'] and not before['claimed']
    assert claim(client).data['reward']['status'] == 'fund_empty'
    decision = GameRewardDecision.objects.get()
    assert decision.amount == 0
    donate(bucky_tnb_wallet, 150)
    # Reading an eligible funded board must never pay or create a wallet.
    assert client.get(BOARD).data['reward']['can_claim']
    assert not Wallet.objects.filter(owner=dmitry).exists()
    response = claim(client)
    assert response.data['reward']['status'] == 'paid'
    assert not response.data['reward']['already_claimed']
    assert response.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert GameRewardDecision.objects.get().pk == decision.pk
    assert StartrailResult.objects.get().path == FULL_PATH
    assert_fund_conserved(50, 150, 100)


@pytest.mark.parametrize('paused', [False, True])
def test_insufficient_or_paused_fund_does_not_partially_pay(bucky_tnb_wallet, dmitry, paused):
    donate(bucky_tnb_wallet, 100 if paused else 99)
    if paused:
        GameFund.objects.filter(pk=1).update(enabled=False)
    response = submit(client_for(dmitry))
    assert response.data['reward']['status'] == 'fund_empty'
    assert response.data['reward']['amount'] == 0
    assert StartrailResult.objects.get().stars == 8
    assert not Wallet.objects.filter(owner=dmitry).exists()
    assert GameFund.objects.get().total_paid == 0


def test_practice_guest_invalid_routes_and_forged_claims_cannot_award(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 200)
    guest = client_for()
    member = client_for(dmitry)
    assert guest.get(BOARD).data['reward']['available']
    assert not guest.get(BOARD).data['reward']['can_claim']
    assert member.get(BOARD, {'seed': 20261224}).data['reward'] == {
        'amount': 100,
        'currency': 'TNB',
        'available': False,
        'claimed': False,
        'can_claim': False,
    }
    assert submit(guest).status_code == claim(guest).status_code == 401
    assert submit(member, [0, 35]).status_code == 400
    assert member.post(CLAIM, {'date': None}, format='json').status_code == 400
    assert claim(member, user=bucky_tnb_wallet.owner_id).status_code == 400
    assert claim(member, seed=123).status_code == 400
    assert claim(member, day=DAY + timedelta(days=1)).status_code == 400
    assert claim(member, day=DAY - timedelta(days=2)).status_code == 400
    assert claim(member).data['reward']['status'] == 'not_eligible'
    assert (
        StartrailResult.objects.count()
        == StartrailDailyReward.objects.count()
        == GameRewardDecision.objects.count()
        == 0
    )
    assert_fund_conserved(200, 200, 0)


def test_member_cannot_claim_someone_elses_saved_perfect_result(bucky_tnb_wallet, dmitry):
    submit(client_for(dmitry))  # Saved against an empty fund.
    donate(bucky_tnb_wallet, 100)
    response = claim(client_for(bucky_tnb_wallet.owner))
    assert response.data['reward']['status'] == 'not_eligible'
    assert response.data['personal_best'] is None
    assert GameRewardDecision.objects.get().status == 'fund_empty'
    assert_fund_conserved(100, 100, 0)


def test_claim_identity_and_profile_counts_span_rule_versions(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 300)
    client = client_for(dmitry)
    assert submit(client).data['reward']['status'] == 'paid'
    StartrailResult.objects.create(user=dmitry, date=DAY, rules_version=2, stars=8, moves=18, path=FULL_PATH)
    assert claim(client).data['reward']['already_claimed']
    assert GameRewardDecision.objects.count() == StartrailDailyReward.objects.count() == 1
    overview = gaming_overview(dmitry)
    assert overview['games'] == overview['recent'] == []
    assert overview['puzzles'] == [
        {
            'game': 'startrail',
            'completed_days': 1,
            'perfect_days': 1,
            'earned': 100,
            'last_played_at': StartrailResult.objects.order_by('-modified_date').first().modified_date,
        }
    ]
    assert_fund_conserved(200, 300, 100)


def test_utc_midnight_grace_allows_yesterday_but_not_an_expired_reward(bucky_tnb_wallet, dmitry):
    client = client_for(dmitry)
    submit(client)
    donate(bucky_tnb_wallet, 200)
    with freeze_time('2026-12-25 00:00:01+00:00'):
        assert claim(client).data['reward']['status'] == 'paid'
        tomorrow = DAY + timedelta(days=1)
        seed = daily_seed(tomorrow)
        path = _solution(BoardRandom(seed))
        assert submit(client, path=path, day=tomorrow).data['reward']['status'] == 'paid'
    with freeze_time('2026-12-26 00:00:01+00:00'):
        assert claim(client).status_code == 400
        assert not client.get(BOARD, {'date': DAY.isoformat()}).data['reward']['can_claim']
    assert StartrailDailyReward.objects.count() == 2
    assert_fund_conserved(0, 200, 200)


def test_configured_reward_amount_and_paid_receipt_are_authoritative(bucky_tnb_wallet, dmitry, monkeypatch):
    monkeypatch.setattr(rewards, 'REWARD_AMOUNT', 125)
    donate(bucky_tnb_wallet, 300)
    client = client_for(dmitry)
    assert client.get(BOARD).data['reward']['amount'] == 125
    assert submit(client).data['reward']['amount'] == 125
    monkeypatch.setattr(rewards, 'REWARD_AMOUNT', 150)
    assert claim(client).data['reward'] == {'status': 'paid', 'amount': 125, 'currency': 'TNB', 'already_claimed': True}
    assert_fund_conserved(175, 300, 125)


def test_payout_failure_rolls_back_money_but_preserves_score_for_retry(bucky_tnb_wallet, dmitry_tnb_wallet):
    donate(bucky_tnb_wallet, 200)
    client = client_for(dmitry_tnb_wallet.owner)
    with patch.object(GameRewardDecision.objects, 'create', side_effect=RuntimeError('ledger unavailable')):
        response = submit(client)
    assert response.status_code == 200
    assert response.data['reward']['status'] == 'retry'
    assert response.data['personal_best'] == {'stars': 8, 'moves': 18}
    assert StartrailResult.objects.get().path == FULL_PATH
    assert StartrailDailyReward.objects.count() == GameRewardDecision.objects.count() == 0
    assert_fund_conserved(200, 200, 0)
    dmitry_tnb_wallet.refresh_from_db()
    assert dmitry_tnb_wallet.balance == 1000
    assert claim(client).data['reward']['status'] == 'paid'
    assert_fund_conserved(100, 200, 100)


def test_score_storage_failure_is_not_hidden_as_a_payout_retry(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 200)
    with patch.object(StartrailResult.objects, 'get_or_create', side_effect=RuntimeError('score unavailable')):
        with pytest.raises(RuntimeError, match='score unavailable'):
            services.save_result(dmitry, DAY, FULL_PATH, {'stars': 8, 'moves': 18})
    assert GameRewardDecision.objects.count() == 0
    assert_fund_conserved(200, 200, 0)


def test_refilled_payout_appears_as_new_win_and_in_earnings_profile_and_hub(bucky_tnb_wallet, dmitry):
    client = client_for(dmitry)
    with freeze_time('2026-12-24 01:00:00+00:00'):
        submit(client)
    donate(bucky_tnb_wallet, 300)
    rewards.settle_computer_reward(game='hex', match_id=999, user_id=bucky_tnb_wallet.owner_id, won=True)
    with freeze_time('2026-12-24 18:00:00+00:00'):
        claim(client)
        assert _latest_wins()[0]['created_date'] == timezone.now()
    assert _latest_wins()[0]['game'] == 'startrail'
    earnings = client.get('/api/game-rewards/leaderboard', {'game': 'startrail'}).data['results']
    assert earnings[0]['user']['id'] == dmitry.pk
    assert earnings[0]['total_earned'] == 100
    overview = client.get(f'/api/user/{dmitry.pk}/games').data
    assert overview['puzzles'][0]['earned'] == 100
    cache.clear()
    hub = client.get('/api/games/hub').data
    assert hub['plays']['startrail'] == {'total': 1, 'week': 1}
    assert hub['latest_wins'][0]['game'] == 'startrail'
    assert any(row['user']['id'] == dmitry.pk and row['total_earned'] == 100 for row in hub['top_earners'])


def race(*actions):
    barrier = Barrier(len(actions))

    def run(action):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(actions)) as executor:
        futures = [executor.submit(run, action) for action in actions]
        return [future.result(timeout=20) for future in futures]


@pytest.mark.django_db(transaction=True)
def test_simultaneous_perfect_saves_and_claims_pay_exactly_once(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 300)
    results = race(
        lambda: services.save_result(dmitry, DAY, FULL_PATH, {'stars': 8, 'moves': 18}),
        lambda: services.save_result(dmitry, DAY, FULL_PATH, {'stars': 8, 'moves': 18}),
    )
    assert sorted(result['reward']['already_claimed'] for result in results) == [False, True]
    assert all(result['reward']['status'] == 'paid' for result in results)
    results = race(*[lambda: services.claim_reward(dmitry, DAY) for _ in range(2)])
    assert all(result['reward']['already_claimed'] for result in results)
    assert GameRewardDecision.objects.count() == StartrailDailyReward.objects.count() == 1
    assert Wallet.objects.get(owner=dmitry).balance == 100
    assert_fund_conserved(200, 300, 100)


@pytest.mark.django_db(transaction=True)
def test_two_players_cannot_overdraw_the_last_reward(bucky_tnb_wallet, dmitry_tnb_wallet):
    donate(bucky_tnb_wallet, 100)
    results = race(
        *[
            lambda user=user: services.save_result(user, DAY, FULL_PATH, {'stars': 8, 'moves': 18})
            for user in (bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner)
        ]
    )
    assert sorted(result['reward']['amount'] for result in results) == [0, 100]
    assert StartrailResult.objects.count() == StartrailDailyReward.objects.count() == 2
    assert_fund_conserved(0, 100, 100)


@pytest.mark.django_db(transaction=True)
def test_cross_game_first_wallet_creation_does_not_deadlock(bucky_tnb_wallet, dmitry):
    donate(bucky_tnb_wallet, 300)
    fund_locked = Event()
    user_locked = Event()

    def board_game():
        close_old_connections()
        try:
            with transaction.atomic():
                GameFund.objects.select_for_update().get(pk=1)
                fund_locked.set()
                assert user_locked.wait(timeout=10)
                return rewards.settle_computer_reward(game='hex', match_id=888, user_id=dmitry.pk, won=True)
        finally:
            connections.close_all()

    original = rewards.settle_startrail_reward

    def puzzle_settlement(receipt):
        user_locked.set()
        return original(receipt)

    def puzzle_game():
        close_old_connections()
        try:
            assert fund_locked.wait(timeout=10)
            return services.save_result(dmitry, DAY, FULL_PATH, {'stars': 8, 'moves': 18})
        finally:
            connections.close_all()

    with patch.object(rewards, 'settle_startrail_reward', side_effect=puzzle_settlement):
        with ThreadPoolExecutor(max_workers=2) as executor:
            board = executor.submit(board_game)
            puzzle = executor.submit(puzzle_game)
            assert board.result(timeout=20)['status'] == 'paid'
            assert puzzle.result(timeout=20)['reward']['status'] == 'paid'
    assert Wallet.objects.get(owner=dmitry).balance == 200
    assert_fund_conserved(100, 300, 200)
