from importlib import import_module
from uuid import uuid4

import pytest
from django.apps import apps

from thenewboston.casino.models import CasinoBet, CasinoFund, CasinoGameConfig, CasinoLedgerEntry
from thenewboston.casino.services import (
    CasinoError,
    casino_summary,
    create_commitment,
    move_funds,
    place_bet,
    reconcile_fund,
)

pytestmark = pytest.mark.django_db

OLD_VERSIONS = {'slots': 2, 'plinko': 1, 'let_it_ride': 1, 'video_poker': 1}
NEW_VERSIONS = {'slots': 3, 'plinko': 2, 'let_it_ride': 2, 'video_poker': 2}
upgrade = import_module('thenewboston.casino.migrations.0006_jackpot_rules')


def test_upgrade_preserves_admin_settings_funds_and_ledger_and_can_be_reversed(bucky_tnb_wallet):
    wallet = bucky_tnb_wallet
    wallet.owner.is_staff = True
    wallet.balance = 3000000
    wallet.save()
    move_funds(user=wallet.owner, amount=2500000, request_id=uuid4(), kind='deposit')
    for game, version in OLD_VERSIONS.items():
        CasinoGameConfig.objects.update_or_create(
            game=game, defaults={'rules_version': version, 'enabled': False, 'min_bet': 30}
        )
    before = reconcile_fund()
    ledger = list(CasinoLedgerEntry.objects.values())

    upgrade.upgrade_jackpot_rules(apps, None)
    upgrade.upgrade_jackpot_rules(apps, None)
    for game, version in NEW_VERSIONS.items():
        config = CasinoGameConfig.objects.get(game=game)
        assert (config.rules_version, config.enabled, config.min_bet) == (version, False, 30)
    assert reconcile_fund() == before
    assert list(CasinoLedgerEntry.objects.values()) == ledger
    wallet.refresh_from_db()
    assert wallet.balance == 500000

    upgrade.restore_previous_rules(apps, None)
    assert (
        dict(CasinoGameConfig.objects.filter(game__in=OLD_VERSIONS).values_list('game', 'rules_version'))
        == OLD_VERSIONS
    )
    assert reconcile_fund() == before


def test_upgrade_does_not_create_missing_games_or_overwrite_future_rules():
    CasinoGameConfig.objects.filter(game='slots').delete()
    CasinoGameConfig.objects.update_or_create(game='plinko', defaults={'rules_version': 99})
    upgrade.upgrade_jackpot_rules(apps, None)
    assert not CasinoGameConfig.objects.filter(game='slots').exists()
    assert CasinoGameConfig.objects.get(game='plinko').rules_version == 99


@pytest.mark.parametrize(
    'game,minimum,required_fund',
    [('slots', 1, 99900), ('plinko', 5, 499500), ('let_it_ride', 3, 300000), ('video_poker', 1, 79900)],
)
def test_new_games_only_open_when_the_minimum_worst_case_payout_is_funded(game, minimum, required_fund):
    CasinoGameConfig.objects.update_or_create(
        game=game, defaults={'enabled': True, 'rules_version': NEW_VERSIONS[game], 'min_bet': 1}
    )
    fund, _ = CasinoFund.objects.update_or_create(
        pk=1, defaults={'balance': required_fund - 1, 'reserved': 0, 'risk_limit_bps': 100, 'enabled': True}
    )
    entry = next(item for item in casino_summary()['games'] if item['id'] == game)
    assert entry['min_bet'] == minimum
    assert not entry['available']

    fund.balance = required_fund
    fund.save()
    entry = next(item for item in casino_summary()['games'] if item['id'] == game)
    assert entry['available']
    assert entry['max_bet'] == minimum


@pytest.mark.parametrize('game', OLD_VERSIONS)
def test_stale_clients_are_rejected_without_consuming_a_commitment_or_charging(game, bucky_tnb_wallet):
    wallet = bucky_tnb_wallet
    wallet.owner.is_staff = True
    wallet.balance = 3000000
    wallet.save()
    move_funds(user=wallet.owner, amount=2500000, request_id=uuid4(), kind='deposit')
    CasinoGameConfig.objects.update_or_create(
        game=game, defaults={'enabled': True, 'rules_version': OLD_VERSIONS[game], 'min_bet': 1}
    )
    commitment = create_commitment(user=wallet.owner)
    upgrade.upgrade_jackpot_rules(apps, None)
    before = reconcile_fund()

    with pytest.raises(CasinoError) as error:
        place_bet(
            user=wallet.owner,
            request_id=uuid4(),
            commitment_id=commitment.pk,
            client_seed='stale-client',
            game=game,
            rules_version=OLD_VERSIONS[game],
            amount=15,
        )
    assert error.value.status == 409
    assert error.value.data['code'] == 'rules_changed'
    commitment.refresh_from_db()
    wallet.refresh_from_db()
    assert commitment.used_at is None
    assert wallet.balance == 500000
    assert not CasinoBet.objects.exists()
    assert reconcile_fund() == before
