from rest_framework import serializers

from thenewboston.chat_rooms.serializers import RoomImageSerializer
from thenewboston.currencies.serializers.currency import CurrencyTinySerializer
from thenewboston.direct_messages.serializers import ConversationUserSerializer
from thenewboston.social.serializers.post_image import PostImageReadSerializer


class SavedItemSerializer(serializers.Serializer):
    """Return a consistent preview of the original, without expanding a post's entire conversation."""

    def to_representation(self, item):
        kind = item.kind
        target = getattr(item, kind)
        author = target.owner if kind in ('post', 'comment') else target.sender
        currency = getattr(target, 'price_currency', None)
        other_user = None
        message_id = None
        post_id = None
        room = None
        images = []
        if kind == 'direct_message':
            partner = target.conversation.get_other_user(item.owner_id)
            other_user = ConversationUserSerializer(partner, context=self.context).data
        elif kind == 'room_message':
            message_id = target.pk
            room = {'id': target.room_id, 'kind': target.room.kind, 'name': target.room.name}
            images = RoomImageSerializer(target.images.all(), many=True, context=self.context).data
        elif kind == 'room_comment':
            message_id = target.message_id
            channel = target.message.room
            room = {'id': channel.pk, 'kind': channel.kind, 'name': channel.name}
        elif kind == 'post':
            post_id = target.pk
            images = PostImageReadSerializer(target.images.all(), many=True, context=self.context).data
        else:
            post_id = target.post_id

        timestamp = serializers.DateTimeField()
        return {
            'kind': kind,
            'target_id': target.pk,
            'saved_at': timestamp.to_representation(item.created_date),
            'created_date': timestamp.to_representation(target.created_date),
            'author': ConversationUserSerializer(author, context=self.context).data,
            'content': target.content,
            'images': images,
            'other_user': other_user,
            'message_id': message_id,
            'post_id': post_id,
            'room': room,
            'price_amount': getattr(target, 'price_amount', None),
            'price_currency': CurrencyTinySerializer(currency, context=self.context).data if currency else None,
        }
