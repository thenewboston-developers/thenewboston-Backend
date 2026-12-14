"""Applications, submissions, revisions and the notifications they send."""

import uuid
from datetime import timedelta

import pytest
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.general.enums import NotificationType
from thenewboston.marketplace import services
from thenewboston.marketplace.constants import MAX_REVISION_REQUESTS
from thenewboston.marketplace.models import (
    ApplicationStatus,
    BountyEscrow,
    BountyEvent,
    BountyStatus,
    EscrowStatus,
)
from thenewboston.notifications.models import Notification

from .factories import (
    make_application,
    make_assigned,
    make_open,
    make_submitted,
    submission_data,
)


def notifications_for(user):
    return list(
        Notification.objects.filter(owner=user).order_by('id').values_list('payload__notification_type', flat=True)
    )


def test_accepting_selects_one_developer_and_declines_the_rest(creator, creator_wallet, developer, outsider):
    bounty = make_open(creator)
    chosen = make_application(bounty, developer)
    other = make_application(bounty, outsider)

    bounty = services.accept_application(
        bounty_id=bounty.pk, application_id=chosen.pk, actor=creator, request_id=uuid.uuid4(), expected_version=2
    )

    chosen.refresh_from_db()
    other.refresh_from_db()
    assert (chosen.status, other.status) == (ApplicationStatus.ACCEPTED, ApplicationStatus.REJECTED)
    assert bounty.developer == developer
    assert bounty.status == BountyStatus.IN_PROGRESS
    assert bounty.work_deadline == bounty.assigned_at + timedelta(days=bounty.work_duration_days)
    # Selection does not release money
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD
    terms = BountyEvent.objects.get(bounty=bounty, event_type='developer_selected').metadata
    assert terms['acceptance_criteria'] == bounty.acceptance_criteria
    assert terms['reward'] == 250
    assert notifications_for(developer) == [NotificationType.MARKETPLACE_APPLICATION_ACCEPTED.value]
    assert notifications_for(outsider) == [NotificationType.MARKETPLACE_APPLICATION_REJECTED.value]
    assert notifications_for(creator) == [NotificationType.MARKETPLACE_APPLICATION_RECEIVED.value] * 2


def test_withdrawn_applications_cannot_be_accepted(creator, creator_wallet, developer):
    bounty = make_open(creator)
    application = make_application(bounty, developer)
    services.withdraw_application(bounty_id=bounty.pk, application_id=application.pk, actor=developer)
    # Withdrawing again is harmless
    services.withdraw_application(bounty_id=bounty.pk, application_id=application.pk, actor=developer)

    with pytest.raises(services.MarketplaceConflict):
        services.accept_application(
            bounty_id=bounty.pk,
            application_id=application.pk,
            actor=creator,
            request_id=uuid.uuid4(),
            expected_version=2,
        )
    # A withdrawn applicant may apply again; a rejected one may not
    make_application(bounty, developer)


def test_rejected_applicants_cannot_reapply(creator, creator_wallet, developer):
    bounty = make_open(creator)
    application = make_application(bounty, developer)
    services.reject_application(bounty_id=bounty.pk, application_id=application.pk, actor=creator)

    with pytest.raises(ValidationError):
        make_application(bounty, developer)
    assert notifications_for(developer) == [NotificationType.MARKETPLACE_APPLICATION_REJECTED.value]


def test_submission_and_revision_history(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    bounty = services.request_revision(
        bounty_id=bounty.pk,
        actor=creator,
        request_id=uuid.uuid4(),
        expected_version=bounty.version,
        feedback='Please add tests',
    )
    assert bounty.status == BountyStatus.REVISION_REQUESTED

    bounty = services.submit_work(
        bounty_id=bounty.pk,
        actor=developer,
        request_id=uuid.uuid4(),
        expected_version=bounty.version,
        data=submission_data(summary='Added tests'),
    )
    bounty = services.approve(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version
    )

    first, second = bounty.submissions.order_by('number')
    assert (first.number, first.revision_feedback, first.revision_requested_at is not None) == (
        1,
        'Please add tests',
        True,
    )
    assert (second.number, second.summary, second.revision_feedback) == (2, 'Added tests', '')
    assert [event.event_type for event in bounty.events.all()] == [
        'created',
        'published',
        'developer_selected',
        'work_submitted',
        'revision_requested',
        'work_submitted',
        'approved',
    ]
    assert notifications_for(developer)[-2:] == [
        NotificationType.MARKETPLACE_REVISION_REQUESTED.value,
        NotificationType.MARKETPLACE_BOUNTY_COMPLETED.value,
    ]
    completed = Notification.objects.filter(owner=developer).latest('id').payload
    assert completed['amount'] == 250
    assert completed['bounty'] == {'id': bounty.pk, 'title': bounty.title, 'reward': 250}
    assert completed['actor']['username'] == creator.username


def test_revision_requests_are_limited(creator, creator_wallet, developer):
    bounty = make_submitted(creator, developer)
    for _ in range(MAX_REVISION_REQUESTS):
        bounty = services.request_revision(
            bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, feedback='x'
        )
        bounty = services.submit_work(
            bounty_id=bounty.pk,
            actor=developer,
            request_id=uuid.uuid4(),
            expected_version=bounty.version,
            data=submission_data(),
        )

    with pytest.raises(ValidationError) as error:
        services.request_revision(
            bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, feedback='x'
        )
    assert error.value.get_codes() == ['revision_limit']
    assert 'approve' in services.permitted_actions(bounty, creator)


def test_only_participants_dispute(creator, creator_wallet, developer, outsider):
    bounty = make_assigned(creator, developer)

    with pytest.raises(PermissionDenied):
        services.dispute(
            bounty_id=bounty.pk, actor=outsider, request_id=uuid.uuid4(), expected_version=bounty.version, reason='x'
        )
    services.dispute(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, reason='x'
    )

    assert notifications_for(developer)[-1] == NotificationType.MARKETPLACE_DISPUTE_OPENED.value


def test_permitted_actions_follow_the_role(creator, creator_wallet, developer, outsider):
    bounty = make_assigned(creator, developer)

    assert services.permitted_actions(bounty, creator) == ['dispute']
    assert services.permitted_actions(bounty, developer) == ['submit', 'abandon', 'dispute']
    assert services.permitted_actions(bounty, outsider) == []


def test_notification_failure_does_not_undo_the_payment(
    creator, creator_wallet, developer, developer_wallet, monkeypatch
):
    bounty = make_submitted(creator, developer)

    def broken_create(**kwargs):
        raise RuntimeError('notification storage is down')

    monkeypatch.setattr(Notification.objects, 'create', broken_create)
    bounty = services.approve(
        bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version
    )

    developer_wallet.refresh_from_db()
    assert bounty.status == BountyStatus.COMPLETED
    assert developer_wallet.balance == 350
