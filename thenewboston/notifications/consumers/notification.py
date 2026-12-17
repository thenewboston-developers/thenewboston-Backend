from time import monotonic

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from thenewboston.general.consumers import AuthenticatedUserConsumer
from thenewboston.general.enums import MessageType
from thenewboston.users import presence

from ..models import Notification


class NotificationConsumer(AuthenticatedUserConsumer):
    presence_connection = None

    def connect(self):
        super().connect()
        user = self.scope['user']
        # Even during a compatibility rollout, only a verified owner can announce their presence.
        if self.group_name and user.is_authenticated and str(user.pk) == self.user_id:
            self.presence_connection = f'{user.pk}:{self.channel_name}'
            self.refresh_presence()

    def disconnect(self, close_code):
        if self.presence_connection:
            presence.disconnect(self.presence_connection)
        super().disconnect(close_code)

    def receive_json(self, content, **kwargs):
        if self.presence_connection and content == {'type': 'heartbeat'} and monotonic() >= self.next_heartbeat:
            self.refresh_presence()

    def refresh_presence(self):
        # Ignore bursts from a single socket so they cannot flood Redis.
        self.next_heartbeat = monotonic() + 10
        presence.heartbeat(self.presence_connection)

    def create_notification(self, event):
        """
        Send notification creation details to the client. The event is expected to contain the 'payload' with
        notification details and 'type' indicating the action.
        """
        total_unread_count = Notification.objects.filter(owner_id=self.user_id, is_read=False).count()

        self.send_json(
            {'notification': event['payload'], 'type': event['type'], 'total_unread_count': total_unread_count}
        )

    def delete_notification(self, event):
        """
        Tell the client that a notification was withdrawn, along with how many unread notifications are left. The
        event is expected to contain the 'payload' with the id of the notification.
        """
        total_unread_count = Notification.objects.filter(owner_id=self.user_id, is_read=False).count()

        self.send_json(
            {
                'notification_id': event['payload']['id'],
                'type': event['type'],
                'total_unread_count': total_unread_count,
            }
        )

    @staticmethod
    def get_group_name(user_id):
        return f'user_{user_id}_notifications'

    @classmethod
    def stream_notification(cls, *, message_type, notification_data):
        """
        Send notification details to the group associated with the notification owner.
        message_type indicates the type of the action and notification_data contains the notification details.
        """
        channel_layer = get_channel_layer()
        notification_owner_id = notification_data['owner']
        notification_event = {'payload': notification_data, 'type': message_type.value}
        async_to_sync(channel_layer.group_send)(cls.get_group_name(notification_owner_id), notification_event)

    @classmethod
    def stream_removal(cls, *, owner_id, notification_id):
        """
        Tell the pages the owner has open that a notification no longer exists, so it leaves their list and their
        count of unread notifications.
        """
        channel_layer = get_channel_layer()
        removal_event = {'payload': {'id': notification_id}, 'type': MessageType.DELETE_NOTIFICATION.value}
        async_to_sync(channel_layer.group_send)(cls.get_group_name(owner_id), removal_event)
