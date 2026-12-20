import json
from time import monotonic

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from thenewboston.general.consumers import AuthenticatedUserConsumer
from thenewboston.general.enums import MessageType
from thenewboston.social.utils.live import stream_typing

from ..models import Conversation, DirectMessageBlock

# The channel of the home page, which everyone can read. It is the one place besides a conversation where a member
# reports typing, and it has no stream of its own that a member could report on.
HOME_CHANNEL = 'general'
# What a connection remembers about the members it reports typing to. Beyond this many it starts over, so a client
# that names one member after another cannot make the server remember them all.
MAX_REMEMBERED_MEMBERS = 200
# The one message a client sends is tiny. Anything longer is not read at all.
MAX_RECEIVED_LENGTH = 200
# How long the answer to "may this member be told that I am typing" is trusted. A block takes this long, at most, to
# silence a connection that was open when it was made.
REACHABILITY_SECONDS = 60
# A member is told that the other one is typing this often at most, however fast the keys are hit
TYPING_INTERVAL_SECONDS = 2


class DirectMessageConsumer(AuthenticatedUserConsumer):
    """
    Streams what happens in the conversations of one member: new, edited and deleted messages, what was read, and who
    is typing. The only thing a client can send is that its member is typing: to another member, or in the home
    channel.
    """

    # Only public channel invalidations go to this group. A private group's changes use the individual streams.
    PUBLIC_CHANNELS = 'public_chat_channels'

    def connect(self):
        user_id = self.scope['url_route']['kwargs']['user_id']

        if not self.is_allowed(user_id):
            self.close()
            return

        self.user_id = user_id
        self.next_home_typing = 0
        self.next_typing = {}
        self.reachable = {}
        self.accept()

        # Private messages go to a proven owner only. A connection that the compatibility mode of the other user
        # streams lets in without a token stays open, and silent.
        user = self.scope['user']
        if user.is_authenticated and str(user.pk) == user_id:
            self.group_name = self.get_group_name(user_id)
            async_to_sync(get_channel_layer().group_add)(self.group_name, self.channel_name)
            async_to_sync(get_channel_layer().group_add)(self.PUBLIC_CHANNELS, self.channel_name)

    def disconnect(self, close_code):
        if self.group_name:
            async_to_sync(get_channel_layer().group_discard)(self.PUBLIC_CHANNELS, self.channel_name)
        super().disconnect(close_code)

    def direct_message_event(self, event):
        self.send_json(event['message'])

    @staticmethod
    def get_group_name(user_id):
        return f'user_{user_id}_direct_messages'

    def is_reachable(self, user_id):
        """Whether the member has a conversation with this one, in which neither blocks the other."""
        own_id = int(self.user_id)
        user_one_id, user_two_id = sorted((own_id, user_id))
        is_blocked = DirectMessageBlock.objects.filter(
            blocker_id__in=(own_id, user_id), blocked_id__in=(own_id, user_id)
        ).exists()
        return (
            not is_blocked
            and Conversation.objects.filter(
                last_message__isnull=False, user_one_id=user_one_id, user_two_id=user_two_id
            ).exists()
        )

    def receive(self, text_data=None, bytes_data=None, **kwargs):
        # Anything that is not understood is ignored. Raising would close the connection and log an error for
        # whatever a client chooses to send.
        if not self.group_name or not text_data or len(text_data) > MAX_RECEIVED_LENGTH:
            return

        try:
            content = json.loads(text_data)
        except ValueError:
            return

        if not isinstance(content, dict) or content.get('type') != 'typing':
            return

        if content.get('channel') == HOME_CHANNEL:
            self.report_typing_in_home_channel()
            return

        user_id = content.get('user')
        if type(user_id) is not int or not 0 < user_id < 2**63 or user_id == int(self.user_id):
            return

        now = monotonic()
        if now < self.next_typing.get(user_id, 0):
            return

        if len(self.next_typing) >= MAX_REMEMBERED_MEMBERS:
            self.next_typing.clear()
            self.reachable.clear()

        # Set first, so a member who cannot be reached costs one lookup per interval at most as well
        self.next_typing[user_id] = now + TYPING_INTERVAL_SECONDS
        is_reachable, expires_at = self.reachable.get(user_id, (False, 0))

        if now >= expires_at:
            is_reachable = self.is_reachable(user_id)
            self.reachable[user_id] = (is_reachable, now + REACHABILITY_SECONDS)

        if is_reachable:
            self.stream(user_id, {'type': MessageType.UPDATE_DIRECT_MESSAGE_TYPING.value, 'user_id': int(self.user_id)})

    def report_typing_in_home_channel(self):
        """Tells everyone who has the home channel open that this member is writing a post there."""
        now = monotonic()
        if now < self.next_home_typing:
            return

        self.next_home_typing = now + TYPING_INTERVAL_SECONDS
        stream_typing(self.scope['user'])

    @classmethod
    def stream(cls, user_id, message):
        """Sends a message to every page the member has open."""
        event = {'message': message, 'type': 'direct_message.event'}
        async_to_sync(get_channel_layer().group_send)(cls.get_group_name(user_id), event)

    @classmethod
    def stream_channel_change(cls, room_id, change, changed_message_id=None):
        message = {'type': 'CHAT_ROOM_CHANGED', 'room_id': room_id, 'kind': 'channel', 'change': change}
        if changed_message_id is not None:
            message['changed_message_id'] = changed_message_id
        event = {'message': message, 'type': 'direct_message.event'}
        async_to_sync(get_channel_layer().group_send)(cls.PUBLIC_CHANNELS, event)
