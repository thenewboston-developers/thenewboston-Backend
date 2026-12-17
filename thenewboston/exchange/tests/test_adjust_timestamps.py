import logging
import uuid
from datetime import timedelta

from django.utils import timezone

from thenewboston.exchange.models import OrderProcessingLock


def test_wallet_timestamp_adjustment_is_informational_and_omits_wallet_details(bucky_yyy_wallet, caplog):
    now = timezone.now()
    trade_at = now + timedelta(minutes=10)
    OrderProcessingLock.objects.create(
        id=uuid.uuid4(), acquired_at=now - timedelta(minutes=5), trade_at=trade_at, extra={}
    )
    wallet = bucky_yyy_wallet
    wallet.modified_date = now
    with caplog.at_level(logging.INFO, logger='thenewboston.general.models.created_modified'):
        wallet.save()

    wallet.refresh_from_db()
    assert wallet.modified_date == trade_at + timedelta(microseconds=1)
    assert [
        (record.levelno, record.message) for record in caplog.records if record.name.endswith('.created_modified')
    ] == [(logging.INFO, f'Adjusting wallets.Wallet.modified_date from {now} to {wallet.modified_date}')]
