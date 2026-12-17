from django.core.exceptions import ValidationError
from django.db import transaction


def transfer_coins(*, sender_wallet, recipient_wallet, amount):
    assert transaction.get_connection().in_atomic_block

    if sender_wallet.pk == recipient_wallet.pk:
        raise ValidationError('You cannot transfer coins to the same wallet.')

    sender_wallet.change_balance(-amount)
    recipient_wallet.change_balance(amount)
