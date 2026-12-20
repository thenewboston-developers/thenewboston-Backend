import uuid
from datetime import timedelta

from django.db import models
from django.utils import timezone

from thenewboston.general.models import CreatedModified


class PokerTable(CreatedModified):
    class Mode(models.TextChoices):
        COMPUTER = 'computer'
        PRIVATE = 'private'
        PUBLIC = 'public'

    class Status(models.TextChoices):
        WAITING = 'waiting'
        PLAYING = 'playing'
        COMPLETE = 'complete'
        CLOSED = 'closed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator = models.ForeignKey('users.User', on_delete=models.PROTECT, null=True)
    guest_session = models.ForeignKey('general.GuestGameSession', on_delete=models.CASCADE, null=True)
    request_id = models.UUIDField()
    mode = models.CharField(max_length=8, choices=Mode)
    status = models.CharField(max_length=8, choices=Status, default=Status.WAITING)
    version = models.PositiveIntegerField(default=1)
    hand_number = models.PositiveIntegerField(default=0)
    # Server secret. All responses must go through engine.public_state.
    hand = models.JSONField(default=dict)
    deadline = models.DateTimeField(null=True, db_index=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(creator__isnull=False, guest_session__isnull=True)
                | models.Q(creator__isnull=True, guest_session__isnull=False, mode='computer'),
                name='holdem_owner',
            ),
            models.UniqueConstraint(fields=['creator', 'request_id'], name='holdem_user_request'),
            models.UniqueConstraint(fields=['guest_session', 'request_id'], name='holdem_guest_request'),
        ]
        indexes = [models.Index(fields=['mode', 'status', '-modified_date'])]

    @classmethod
    def live(cls):
        return cls.objects.exclude(status=cls.Status.CLOSED).filter(
            modified_date__gt=timezone.now() - timedelta(days=1)
        )

    @classmethod
    def mine(cls, user, session):
        tables = cls.live().order_by('-modified_date')
        if session:
            return tables.filter(guest_session=session).annotate(viewer=models.Value(0))
        # Join only this user's membership. A null position is an invitation, not a seat.
        return tables.filter(members__user=user, members__left=False).annotate(viewer=models.F('members__position'))


class PokerMember(models.Model):
    table = models.ForeignKey(PokerTable, on_delete=models.CASCADE, related_name='members')
    user = models.ForeignKey('users.User', on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField(null=True)
    left = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['table', 'user'], name='holdem_one_membership'),
            models.UniqueConstraint(fields=['table', 'position'], name='holdem_one_seat'),
        ]
        ordering = ['position']
