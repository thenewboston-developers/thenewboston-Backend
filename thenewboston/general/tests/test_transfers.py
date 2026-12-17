import pytest
from django.core.exceptions import ValidationError

from thenewboston.general.utils.transfers import transfer_coins
from thenewboston.wallets.models import Wallet


@pytest.mark.django_db
def test_transfer_rejects_two_instances_of_the_same_wallet(bucky_tnb_wallet):
    recipient = Wallet.objects.get(pk=bucky_tnb_wallet.pk)
    balance = bucky_tnb_wallet.balance

    with pytest.raises(ValidationError, match='same wallet'):
        transfer_coins(sender_wallet=bucky_tnb_wallet, recipient_wallet=recipient, amount=5)

    bucky_tnb_wallet.refresh_from_db()
    assert bucky_tnb_wallet.balance == balance
