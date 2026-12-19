"""
What can happen to a conversation: a message is sent, edited or deleted, a member reads it, a member blocks the other.
Everything here runs in a transaction, the one of the request, and takes the row lock of the conversation first, so two
messages sent at the same moment keep their order and the counts of unread messages stay right.
"""

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, Throttled, ValidationError

from thenewboston.general.utils.transfers import transfer_coins
from thenewboston.wallets.models import Wallet

from .constants import NEW_CONVERSATION_LIMIT, NEW_CONVERSATION_PERIOD
from .models import Conversation, DirectMessage, DirectMessageBlock

User = get_user_model()


def get_blocks(user_id, other_user_ids):
    """The blocks between a member and others, in either direction, as `(blocker id, blocked id)` pairs."""
    if not other_user_ids:
        return set()

    blocks = DirectMessageBlock.objects.filter(
        Q(blocker_id=user_id, blocked_id__in=other_user_ids) | Q(blocker_id__in=other_user_ids, blocked_id=user_id)
    )
    return set(blocks.values_list('blocker_id', 'blocked_id'))


def get_other_user(user, user_id, *, active_only=False, allow_self=True):
    """
    The member whose conversation with `user` a request names. A conversation with someone whose account was
    deactivated can still be read, but nothing new can be sent to them.
    """
    if user_id == user.pk and not allow_self:
        raise NotFound('You cannot block yourself.')

    other_user = user if user_id == user.pk else User.objects.filter(pk=user_id).first()
    if other_user is None or (active_only and not other_user.is_active):
        raise NotFound('This member does not exist.')

    return other_user


def _attach_members(conversation, user, other_user):
    # Both are loaded already, so reading them from the conversation needs no query
    members = sorted((user, other_user), key=lambda member: member.pk)
    conversation.user_one, conversation.user_two = members
    return conversation


def find_conversation(user, other_user, *, for_update=False):
    user_one_id, user_two_id = sorted((user.pk, other_user.pk))
    queryset = Conversation.objects.filter(user_one_id=user_one_id, user_two_id=user_two_id)

    if for_update:
        queryset = queryset.select_for_update(of=('self',))

    conversation = queryset.select_related('last_message__price_currency').first()
    return _attach_members(conversation, user, other_user) if conversation else None


def new_conversation(user, other_user):
    """A conversation that is not stored (yet): what two members have before the first message."""
    return _attach_members(Conversation(initiator=user), user, other_user)


def get_total_unread_count(user_id):
    totals = Conversation.objects.filter(Q(user_one_id=user_id) | Q(user_two_id=user_id)).aggregate(
        user_one=Sum('user_one_unread_count', filter=Q(user_one_id=user_id)),
        user_two=Sum('user_two_unread_count', filter=Q(user_two_id=user_id)),
    )
    return (totals['user_one'] or 0) + (totals['user_two'] or 0)


def _count_unread(conversation, user_id):
    return (
        conversation.messages.filter(id__gt=conversation.get_last_read_message_id(user_id))
        .exclude(sender_id=user_id)
        .count()
    )


def _check_can_start_conversation(sender):
    since = timezone.now() - NEW_CONVERSATION_PERIOD
    started = Conversation.objects.filter(initiator=sender, created_date__gte=since)
    if started.exclude(user_one=sender, user_two=sender).count() >= NEW_CONVERSATION_LIMIT:
        raise Throttled(detail='You have started a lot of new conversations today. Please try again tomorrow.')


def _get_or_create_conversation(sender, recipient):
    conversation = find_conversation(sender, recipient, for_update=True)
    if conversation:
        return conversation

    if sender.pk != recipient.pk:
        _check_can_start_conversation(sender)
    conversation = new_conversation(sender, recipient)

    try:
        # In a savepoint, so that losing to the other member, who wrote at the same moment, leaves the request usable
        with transaction.atomic():
            conversation.save()
    except IntegrityError:
        conversation = find_conversation(sender, recipient, for_update=True)

    return conversation


def _send_coins(*, sender, recipient, currency, amount):
    # Lock existing wallets in a consistent order, including when the members send in opposite directions.
    wallets = {
        wallet.owner_id: wallet
        for wallet in Wallet.objects.select_for_update()
        .filter(currency=currency, owner__in=(sender, recipient))
        .order_by('pk')
    }
    sender_wallet = wallets.get(sender.pk)
    if not sender_wallet or sender_wallet.balance < amount:
        raise ValidationError({'price_amount': [f'Insufficient {currency.ticker} balance.']})

    recipient_wallet = wallets.get(recipient.pk)
    if recipient_wallet is None:
        recipient_wallet, _ = Wallet.objects.select_for_update().get_or_create(owner=recipient, currency=currency)

    if recipient_wallet.balance + amount > 2**63 - 1:
        raise ValidationError({'price_amount': ['The receiving wallet cannot hold this amount.']})

    transfer_coins(sender_wallet=sender_wallet, recipient_wallet=recipient_wallet, amount=amount)


@transaction.atomic
def send_message(*, sender, recipient, content, client_id=None, price_amount=None, price_currency=None):
    """Returns the message, its conversation, and whether this call is the one that sent it."""
    if price_amount is not None and sender.pk == recipient.pk:
        raise ValidationError({'price_amount': ['You cannot send coins to yourself.']})

    blocks = get_blocks(sender.pk, [recipient.pk])
    if (sender.pk, recipient.pk) in blocks:
        raise PermissionDenied('Unblock this member to send them a message.')
    if blocks:
        raise PermissionDenied('You cannot send messages to this member.')

    conversation = _get_or_create_conversation(sender, recipient)

    # After the lock: a repeated request waits here for the first one and then finds what it sent
    if client_id:
        message = (
            DirectMessage.objects.select_related('price_currency').filter(sender=sender, client_id=client_id).first()
        )
        if message:
            if message.conversation_id != conversation.pk:
                raise ValidationError({'client_id': ['This id belongs to a message in another conversation.']})
            if (
                message.price_amount != price_amount
                or message.price_currency != price_currency
                or (price_amount is not None and message.content != content)
            ):
                raise ValidationError({'client_id': ['This id was already used for a different message.']})
            message.conversation = conversation
            return message, conversation, False

    message = DirectMessage.objects.create(
        client_id=client_id,
        content=content,
        conversation=conversation,
        price_amount=price_amount,
        price_currency=price_currency,
        sender=sender,
    )
    if price_amount is not None:
        _send_coins(sender=sender, recipient=recipient, currency=price_currency, amount=price_amount)

    conversation.last_message = message
    conversation.last_message_date = message.created_date
    changed = [
        'last_message',
        'last_message_date',
        'modified_date',
        # Whoever answers has seen what they answer to
        *conversation.set_read_state(sender.pk, last_read_message_id=message.pk, unread_count=0),
    ]
    if sender.pk != recipient.pk:
        changed += conversation.set_read_state(
            recipient.pk, unread_count=conversation.get_unread_count(recipient.pk) + 1
        )
    conversation.save(update_fields=changed)

    return message, conversation, True


def mark_read(*, conversation, user, message_id=None):
    """
    Records that a member has read the conversation up to a message, by default the latest one. Returns whether that
    changed anything. `conversation` must be locked.
    """
    latest_message_id = conversation.last_message_id or 0
    target = latest_message_id if message_id is None else min(message_id, latest_message_id)
    current = conversation.get_last_read_message_id(user.pk)

    if target <= current:
        return False

    # Set before the count, which reads it
    changed = conversation.set_read_state(user.pk, last_read_message_id=target)
    changed += conversation.set_read_state(user.pk, unread_count=_count_unread(conversation, user.pk))
    conversation.save(update_fields=changed)

    return True


def edit_message(*, message, content):
    """Returns whether the text changed."""
    if message.content == content:
        return False

    message.content = content
    message.edited_date = timezone.now()
    message.save(update_fields=['content', 'edited_date', 'modified_date'])

    return True


def delete_message(*, conversation, message):
    """Deletes a message for both members. `conversation` must be locked."""
    was_last_message = conversation.last_message_id == message.pk
    recipient_id = conversation.get_other_user_id(message.sender_id)
    message.delete()
    changed = []

    if was_last_message:
        last_message = conversation.messages.order_by('-id').first()
        conversation.last_message = last_message
        conversation.last_message_date = last_message.created_date if last_message else None
        changed += ['last_message', 'last_message_date']

    # The message may have been one the other member had not read yet
    changed += conversation.set_read_state(recipient_id, unread_count=_count_unread(conversation, recipient_id))
    conversation.save(update_fields=changed)


def block(*, user, other_user):
    """Returns whether the block is new."""
    try:
        with transaction.atomic():
            _, created = DirectMessageBlock.objects.get_or_create(blocker=user, blocked=other_user)
    except IntegrityError:
        # Asked twice at the same moment
        return False

    return created


def unblock(*, user, other_user):
    """Returns whether there was a block to remove."""
    deleted, _ = DirectMessageBlock.objects.filter(blocker=user, blocked=other_user).delete()
    return bool(deleted)
