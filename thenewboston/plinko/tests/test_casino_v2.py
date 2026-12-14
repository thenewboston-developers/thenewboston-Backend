from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from thenewboston.casino import services
from thenewboston.casino.fairness import FairRandom
from thenewboston.casino.models import CasinoBet, CasinoFund, CasinoGameConfig, CasinoLedgerEntry
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db


@pytest.fixture
def funded(bucky_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    owner = bucky_tnb_wallet.owner
    owner.is_staff = True
    owner.save(update_fields=['is_staff'])
    Wallet.objects.filter(pk=bucky_tnb_wallet.pk).update(balance=1_000_000)
    CasinoGameConfig.objects.update_or_create(
        game='plinko', defaults={'enabled': True, 'rules_version': 2, 'min_bet': 5}
    )
    services.move_funds(user=owner, amount=500_000, request_id=uuid4(), kind='deposit')
    return owner


def wager(user, amount=5):
    commitment = services.create_commitment(user=user)
    return {
        'user': user,
        'request_id': uuid4(),
        'commitment_id': commitment.pk,
        'client_seed': 'plinko-v2-test-client',
        'game': 'plinko',
        'amount': amount,
        'rules_version': 2,
    }


def test_public_catalog_exposes_playable_limits_and_fractional_pockets(funded):
    client = APIClient()
    game = next(game for game in client.get('/api/casino').data['games'] if game['id'] == 'plinko')
    assert game['name'] == 'Lumen Switchback'
    assert game['available'] and game['enabled']
    assert (game['min_bet'], game['max_bet'], game['bet_increment']) == (5, 5, 5)
    assert (game['rules_version'], game['max_multiplier'], game['rows']) == (2, 1000, 16)
    assert game['payout_table'][8]['multiplier'] == 0.2
    CasinoFund.objects.filter(pk=1).update(balance=499_499)
    game = next(game for game in client.get('/api/casino').data['games'] if game['id'] == 'plinko')
    assert not game['available'] and game['max_bet'] == 0


@pytest.mark.parametrize('draw,slot,payout', [(0, 0, 5000), (65535, 16, 5000), (1, 1, 650), (255, 8, 1)])
def test_jackpot_intermediate_and_partial_returns_settle_and_replay_exactly(funded, monkeypatch, draw, slot, payout):
    monkeypatch.setattr(FairRandom, 'below', lambda self, bound: draw)
    payload = wager(funded)
    bet, fund, wallet = services.place_bet(**payload)
    assert bet.result['slot'] == slot
    assert type(bet.payout) is int and bet.payout == payout
    assert bet.house_exposure == 4995
    assert wallet.balance == 499_995 + payout
    assert fund.balance == 500_005 - payout
    repeated, _, _ = services.place_bet(**payload)
    assert repeated.pk == bet.pk and repeated.payout == payout
    assert CasinoLedgerEntry.objects.filter(bet=bet, kind='payout').count() == 1
    assert services.reconcile_fund()['reserved'] == 0


@pytest.mark.parametrize('amount', [1, 4, 6, 10])
def test_invalid_denomination_and_over_limit_stakes_reject_before_drawing_or_charging(funded, amount):
    payload = wager(funded, amount=amount)
    with patch.object(FairRandom, 'below', side_effect=AssertionError('must reject before drawing')) as draw:
        with pytest.raises(services.CasinoError):
            services.place_bet(**payload)
    draw.assert_not_called()
    assert not CasinoBet.objects.exists()
    assert services.reconcile_fund()['balance'] == 500_000
    assert Wallet.objects.get(owner=funded, currency__ticker='TNB').balance == 500_000


@pytest.mark.parametrize('draw,payout', [(0, 5000), (255, 1)])
def test_recovery_uses_the_reserved_version_and_exact_payout(funded, monkeypatch, draw, payout):
    monkeypatch.setattr(FairRandom, 'below', lambda self, bound: draw)
    with patch.object(services, '_settle_locked', side_effect=lambda **kwargs: kwargs['bet']):
        bet, fund, _ = services.place_bet(**wager(funded))
    assert fund.reserved == 5000
    CasinoGameConfig.objects.filter(game='plinko').update(enabled=False, rules_version=1)
    recovered = services.settle_bet(bet_id=bet.pk)
    assert recovered.rules_version == 2
    assert recovered.status == 'settled' and recovered.payout == payout
    assert services.settle_bet(bet_id=bet.pk).payout == payout
    assert CasinoLedgerEntry.objects.filter(bet=bet, kind='payout').count() == 1
    assert services.reconcile_fund()['reserved'] == 0
