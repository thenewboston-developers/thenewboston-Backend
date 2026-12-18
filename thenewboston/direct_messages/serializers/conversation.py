from django.contrib.auth import get_user_model
from rest_framework import serializers

from thenewboston.general.serializers import PreviewField

from .direct_message import DirectMessageReadSerializer
from ..models import Conversation

User = get_user_model()


class ConversationUserSerializer(serializers.ModelSerializer):
    avatar_thumbnail = PreviewField(image_field='avatar')

    class Meta:
        model = User
        fields = ('avatar', 'avatar_thumbnail', 'id', 'username')
        read_only_fields = fields


class ConversationReadSerializer(serializers.ModelSerializer):
    """
    A conversation the way one of its two members sees it: who it is with, and what that member has yet to read. It
    needs the following in its context:

    - `viewer_id`: the member it is serialized for, who is not always the author of the request
    - `blocks`: the `(blocker id, blocked id)` pairs that exist between the viewer and the other members
    - `online_user_ids` (optional): the members who are connected now. Without it `user` carries no `is_online`, and
      whoever receives the conversation keeps what they knew.
    """

    is_blocked_by_me = serializers.SerializerMethodField()
    is_blocked_by_user = serializers.SerializerMethodField()
    last_message = DirectMessageReadSerializer(read_only=True)
    last_read_message_id = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    user = serializers.SerializerMethodField()
    user_last_read_message_id = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = (
            'created_date',
            'id',
            'is_blocked_by_me',
            'is_blocked_by_user',
            'last_message',
            'last_read_message_id',
            'unread_count',
            'user',
            'user_last_read_message_id',
        )
        read_only_fields = fields

    @property
    def viewer_id(self):
        return self.context['viewer_id']

    def get_is_blocked_by_me(self, conversation):
        return (self.viewer_id, conversation.get_other_user_id(self.viewer_id)) in self.context['blocks']

    def get_is_blocked_by_user(self, conversation):
        return (conversation.get_other_user_id(self.viewer_id), self.viewer_id) in self.context['blocks']

    def get_last_read_message_id(self, conversation):
        return conversation.get_last_read_message_id(self.viewer_id)

    def get_unread_count(self, conversation):
        return conversation.get_unread_count(self.viewer_id)

    def get_user(self, conversation):
        user = conversation.get_other_user(self.viewer_id)
        data = ConversationUserSerializer(user, context=self.context).data
        online_user_ids = self.context.get('online_user_ids')

        if online_user_ids is not None:
            data['is_online'] = user.pk in online_user_ids

        return data

    def get_user_last_read_message_id(self, conversation):
        # How far the other member has read, which is what puts "Seen" under a message
        return conversation.get_last_read_message_id(conversation.get_other_user_id(self.viewer_id))
