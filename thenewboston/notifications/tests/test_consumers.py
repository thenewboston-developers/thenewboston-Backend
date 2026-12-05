from unittest.mock import Mock

from model_bakery import baker

from thenewboston.general.enums import MessageType
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification


def test_a_withdrawn_notification_is_named_with_the_count_of_unread_ones_left(bucky):
    Notification.objects.create(owner=bucky, payload={})
    Notification.objects.create(owner=bucky, payload={}, is_read=True)
    Notification.objects.create(owner=baker.make('users.User'), payload={})
    consumer = NotificationConsumer()
    consumer.user_id = bucky.id
    consumer.send_json = Mock()

    consumer.delete_notification({'payload': {'id': 7}, 'type': MessageType.DELETE_NOTIFICATION.value})

    consumer.send_json.assert_called_once_with(
        {'notification_id': 7, 'type': 'delete.notification', 'total_unread_count': 1}
    )
