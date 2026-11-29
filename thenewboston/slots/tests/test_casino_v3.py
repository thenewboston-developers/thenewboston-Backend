from unittest.mock import patch
from uuid import uuid4

import pytest

from thenewboston.casino import services
from thenewboston.casino.fairness import FairRandom
from thenewboston.casino.models import CasinoBet, CasinoGameConfig, CasinoLedgerEntry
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
        game='slots', defaults={'enabled': True, 'rules_version': 3, 'min_bet': 1}
    )
    services.move_funds(user=owner, amount=500_000, request_id=uuid4(), kind='deposit')
    return owner


def wager(user, amount=5):
    commitment = services.create_commitment(user=user)
    return {
        'user': user,
        'request_id': uuid4(),
        'commitment_id': commitment.pk,
        'client_seed': 'slots-v3-test-client',
        'game': 'slots',
        'amount': amount,
        'rules_version': 3,
    }


def test_jackpot_is_fully_reserved_and_recovery_is_idempotent(funded, monkeypatch):
    monkeypatch.setattr(FairRandom, 'below', lambda self, bound: 99999)
    with patch.object(services, '_settle_locked', side_effect=lambda **kwargs: kwargs['bet']):
        bet, fund, _ = services.place_bet(**wager(funded))
    assert (bet.house_exposure, fund.reserved) == (4995, 5000)
    assert bet.result['symbols'] == ['gold_seven'] * 3
    CasinoGameConfig.objects.filter(game='slots').update(enabled=False, rules_version=2)
    recovered = services.settle_bet(bet_id=bet.pk)
    assert recovered.rules_version == 3 and recovered.payout == 5000
    assert services.settle_bet(bet_id=bet.pk).payout == 5000
    assert CasinoLedgerEntry.objects.filter(bet=bet, kind='payout').count() == 1
    assert services.reconcile_fund()['reserved'] == 0
    assert Wallet.objects.get(owner=funded, currency__ticker='TNB').balance == 504_995


def test_larger_jackpot_reduces_accepted_wagers_before_an_outcome_is_drawn(funded):
    payload = wager(funded, amount=6)
    with patch.object(FairRandom, 'below', side_effect=AssertionError('must reject before drawing')) as draw:
        with pytest.raises(services.CasinoError, match='permitted range'):
            services.place_bet(**payload)
    draw.assert_not_called()
    assert not CasinoBet.objects.exists()
    assert services.reconcile_fund()['balance'] == 500_000
