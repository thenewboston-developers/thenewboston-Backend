"""Notifications for the people a bounty transition concerns.

They are written inside the transition's transaction, so a rolled back transition takes its notifications with it,
and streamed to the recipient's open pages only after that transaction commits. A notification that cannot be written
or streamed is logged and skipped: it never undoes the transition or the payment it describes.
"""

import logging

from django.db import transaction

from thenewboston.general.enums import MessageType, NotificationType
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.notifications.serializers.notification import NotificationReadSerializer

logger = logging.getLogger(__name__)


def _person(user):
    if user is None:
        return None
    return {'id': user.pk, 'username': user.username, 'avatar': user.avatar.url if user.avatar else None}


def _bounty(bounty):
    return {'id': bounty.pk, 'title': bounty.title, 'reward': bounty.reward}


def _stream(notification):
    def stream():
        try:
            NotificationConsumer.stream_notification(
                message_type=MessageType.CREATE_NOTIFICATION,
                notification_data=NotificationReadSerializer(notification).data,
            )
        except Exception:
            logger.exception('Could not stream marketplace notification %s', notification.pk)

    apply_on_commit(stream)


def _notify(owner_id, notification_type, bounty, actor, **extra):
    if owner_id is None or (actor is not None and owner_id == actor.pk):
        return
    payload = {
        'notification_type': notification_type.value,
        'actor': _person(actor),
        'bounty': _bounty(bounty),
        **extra,
    }
    try:
        # A savepoint, so a failed insert leaves the surrounding transition usable
        with transaction.atomic():
            notification = Notification.objects.create(owner_id=owner_id, payload=payload)
    except Exception:
        logger.exception('Could not save marketplace notification for user %s', owner_id)
        return
    _stream(notification)


def application_received(bounty, application, actor):
    _notify(
        bounty.creator_id,
        NotificationType.MARKETPLACE_APPLICATION_RECEIVED,
        bounty,
        actor,
        application_id=application.pk,
        estimated_days=application.estimated_days,
    )


def application_accepted(bounty, application, actor):
    _notify(
        application.applicant_id,
        NotificationType.MARKETPLACE_APPLICATION_ACCEPTED,
        bounty,
        actor,
        work_deadline=bounty.work_deadline.isoformat(),
    )


def application_rejected(bounty, application, actor):
    _notify(application.applicant_id, NotificationType.MARKETPLACE_APPLICATION_REJECTED, bounty, actor)


def work_submitted(bounty, submission, actor):
    _notify(bounty.creator_id, NotificationType.MARKETPLACE_WORK_SUBMITTED, bounty, actor, number=submission.number)


def revision_requested(bounty, actor):
    _notify(bounty.developer_id, NotificationType.MARKETPLACE_REVISION_REQUESTED, bounty, actor)


def bounty_completed(owner_id, bounty, actor, amount):
    """The work was approved, or staff released the reward: `amount` TNB went to the developer."""
    _notify(owner_id, NotificationType.MARKETPLACE_BOUNTY_COMPLETED, bounty, actor, amount=amount)


def bounty_closed(owner_id, bounty, actor):
    """A bounty someone applied to was cancelled or expired before they were selected."""
    _notify(owner_id, NotificationType.MARKETPLACE_BOUNTY_CLOSED, bounty, actor, status=bounty.status)


def bounty_expired(bounty, amount):
    _notify(bounty.creator_id, NotificationType.MARKETPLACE_BOUNTY_EXPIRED, bounty, None, refunded_amount=amount)


def assignment_abandoned(bounty, actor, amount):
    _notify(bounty.creator_id, NotificationType.MARKETPLACE_ASSIGNMENT_ABANDONED, bounty, actor, refunded_amount=amount)


def dispute_opened(owner_id, bounty, actor):
    _notify(owner_id, NotificationType.MARKETPLACE_DISPUTE_OPENED, bounty, actor)


def dispute_resolved(bounty, actor, resolution, amount):
    for owner_id in (bounty.creator_id, bounty.developer_id):
        # Staff decisions are announced without naming the staff member
        _notify(
            owner_id,
            NotificationType.MARKETPLACE_DISPUTE_RESOLVED,
            bounty,
            None,
            resolution=resolution,
            amount=amount,
        )
