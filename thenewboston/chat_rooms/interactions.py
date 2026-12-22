"""Channel post interactions share membership locks, transfers and mentions with the existing flows."""

from django.db.models import Q
from rest_framework.exceptions import ValidationError

from thenewboston.general.enums import NotificationType
from thenewboston.general.utils.text import truncate_text
from thenewboston.general.utils.transfers import transfer_coins
from thenewboston.notifications.models import Notification
from thenewboston.social.utils.mentions import derive_mentioned_user_ids, validate_mentioned_user_ids
from thenewboston.users.serializers.user import UserWithThumbnailSerializer
from thenewboston.wallets.models import Wallet

from .models import RoomMessageComment


def mentioned_user_ids(data):
    if 'mentioned_user_ids' in data:
        return validate_mentioned_user_ids(content=data['content'], mentioned_user_ids=data['mentioned_user_ids'])
    return derive_mentioned_user_ids(data['content'])


def notify_activity(*, message, actor, request, activity, owner_id=None, comment=None, emoji=None):
    owner_id = owner_id or message.sender_id
    if owner_id == actor.pk:
        return

    # Likes and emoji can be toggled without filling the author's notifications with repeats.
    if (
        activity in ('like', 'reaction')
        and Notification.objects.filter(
            owner_id=owner_id,
            payload__notification_type=NotificationType.CHAT_ROOM_ACTIVITY.value,
            payload__message_id=message.pk,
            payload__activity=activity,
            payload__actor__id=actor.pk,
        ).exists()
    ):
        return

    payload = {
        'notification_type': NotificationType.CHAT_ROOM_ACTIVITY.value,
        'activity': activity,
        'actor': UserWithThumbnailSerializer(actor, context={'request': request}).data,
        'room_id': message.room_id,
        'room_name': message.room.name,
        'message_id': message.pk,
        'preview': truncate_text(comment.content if comment is not None else message.content),
    }
    if comment is not None:
        payload['comment_id'] = comment.pk
    if emoji is not None:
        payload['emoji'] = emoji
    Notification(owner_id=owner_id, payload=payload).save(should_stream=True)


def notify_comment(*, comment, message, request, mention_ids, is_new):
    targets = set(mention_ids) - {comment.sender_id}
    for user_id in targets:
        notify_activity(
            message=message,
            actor=comment.sender,
            request=request,
            activity='mention',
            owner_id=user_id,
            comment=comment,
        )
    if is_new and message.sender_id not in targets:
        notify_activity(message=message, actor=comment.sender, request=request, activity='comment', comment=comment)


def transfer_tip(*, sender, recipient, amount, currency):
    if sender.pk == recipient.pk:
        raise ValidationError({'price_amount': ['You cannot tip your own post.']})

    # Same order as direct-message transfers, including tips sent in opposite directions in different channels.
    wallets = {
        wallet.owner_id: wallet
        for wallet in Wallet.objects.select_for_update()
        .filter(currency=currency, owner__in=(sender, recipient))
        .order_by('pk')
    }
    sender_wallet = wallets.get(sender.pk)
    if sender_wallet is None or sender_wallet.balance < amount:
        raise ValidationError({'price_amount': [f'Insufficient {currency.ticker} balance.']})
    recipient_wallet = wallets.get(recipient.pk)
    if recipient_wallet is None:
        recipient_wallet, _ = Wallet.objects.select_for_update().get_or_create(owner=recipient, currency=currency)
    if recipient_wallet.balance + amount > 2**63 - 1:
        raise ValidationError({'price_amount': ['The receiving wallet cannot hold this amount.']})
    transfer_coins(sender_wallet=sender_wallet, recipient_wallet=recipient_wallet, amount=amount)


def create_comment(*, message, request, data):
    # The caller holds the room lock, so a request retry sees the committed comment before moving any coins.
    if client_id := data.get('client_id'):
        existing = RoomMessageComment.objects.filter(message=message, sender=request.user, client_id=client_id).first()
        if existing:
            if (
                existing.content != data['content']
                or existing.price_amount != data.get('price_amount')
                or existing.price_currency_id != getattr(data.get('price_currency'), 'pk', None)
            ):
                raise ValidationError({'client_id': ['This client id was already used for another comment.']})
            return existing, False

    mentions = mentioned_user_ids(data)
    if data.get('price_amount') is not None:
        transfer_tip(
            sender=request.user,
            recipient=message.sender,
            amount=data['price_amount'],
            currency=data['price_currency'],
        )
    comment = RoomMessageComment.objects.create(
        message=message,
        sender=request.user,
        **{key: value for key, value in data.items() if key != 'mentioned_user_ids'},
    )
    comment.mentioned_users.set(mentions)
    notify_comment(comment=comment, message=message, request=request, mention_ids=mentions, is_new=True)
    return comment, True


def remove_stale_mentions(comment, mention_ids):
    # An edited comment must not keep directing former mentioned users to text that no longer mentions them.
    Notification.objects.filter(
        payload__notification_type=NotificationType.CHAT_ROOM_ACTIVITY.value,
        payload__comment_id=comment.pk,
        payload__activity='mention',
    ).exclude(Q(owner_id__in=mention_ids) | Q(owner_id=comment.message.sender_id)).delete()
