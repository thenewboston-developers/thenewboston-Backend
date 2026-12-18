"""Timeouts, staff moderation in the Django admin, and the escrow reconciliation report."""

import uuid
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from freezegun import freeze_time

from thenewboston.general.enums import NotificationType
from thenewboston.marketplace import services
from thenewboston.marketplace.constants import REVIEW_PERIOD, SELECTION_PERIOD
from thenewboston.marketplace.management.commands.reconcile_marketplace_escrow import find_problems
from thenewboston.marketplace.models import (
    ApplicationStatus,
    Bounty,
    BountyEscrow,
    BountyStatus,
    EscrowStatus,
)
from thenewboston.marketplace.tasks import sweep_marketplace_bounties
from thenewboston.notifications.models import Notification

from .factories import make_application, make_assigned, make_open, make_submitted, make_user


def notifications_for(user):
    return list(Notification.objects.filter(owner=user).order_by('id').values_list('payload__notification_type', flat=True))


# Timeouts


def test_open_bounties_expire_and_refund_after_the_selection_period(creator, creator_wallet, developer):
    bounty = make_open(creator)
    application = make_application(bounty, developer)
    expiry = bounty.application_deadline + SELECTION_PERIOD

    with freeze_time(expiry - timedelta(seconds=1)):
        assert sweep_marketplace_bounties() == 0
    with freeze_time(expiry):
        assert sweep_marketplace_bounties() == 1
        assert sweep_marketplace_bounties() == 0  # retry-safe

    bounty.refresh_from_db()
    creator_wallet.refresh_from_db()
    application.refresh_from_db()
    assert bounty.status == BountyStatus.EXPIRED
    assert creator_wallet.balance == 1000
    assert application.status == ApplicationStatus.REJECTED
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.REFUNDED
    assert notifications_for(creator)[-1] == NotificationType.MARKETPLACE_BOUNTY_EXPIRED.value
    assert notifications_for(developer)[-1] == NotificationType.MARKETPLACE_BOUNTY_CLOSED.value


def test_unreviewed_work_goes_to_staff_without_moving_money(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)

    with freeze_time(timezone.now() + REVIEW_PERIOD + timedelta(seconds=1)):
        assert sweep_marketplace_bounties() == 1

    bounty.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert bounty.status == BountyStatus.DISPUTED
    assert bounty.dispute.opened_by is None
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD
    assert developer_wallet.balance == 100
    assert bounty.events.latest('version').event_type == 'review_timed_out'


def test_overdue_work_goes_to_staff(creator, creator_wallet, developer):
    bounty = make_assigned(creator, developer)

    with freeze_time(bounty.timeout_at - timedelta(seconds=1)):
        assert sweep_marketplace_bounties() == 0
    with freeze_time(bounty.timeout_at):
        assert sweep_marketplace_bounties() == 1

    bounty.refresh_from_db()
    assert bounty.status == BountyStatus.DISPUTED
    assert BountyEscrow.objects.get(bounty=bounty).outstanding_amount == 250


def test_sweep_is_bounded_and_isolates_failures(creator, creator_wallet, monkeypatch):
    creator_wallet.balance = 10_000
    creator_wallet.save()
    bounties = [make_open(creator, reward=10) for _ in range(3)]
    monkeypatch.setattr('thenewboston.marketplace.tasks.SWEEP_BATCH_SIZE', 2)
    original = services.process_timeout
    calls = []

    def flaky(bounty_id, now=None):
        calls.append(bounty_id)
        if len(calls) == 1:
            raise RuntimeError('one bad bounty')
        return original(bounty_id, now=now)

    monkeypatch.setattr('thenewboston.marketplace.tasks.process_timeout', flaky)
    with freeze_time(bounties[0].timeout_at + timedelta(seconds=1)):
        assert sweep_marketplace_bounties() == 1
        assert len(calls) == 2
        assert sweep_marketplace_bounties() == 2


def test_reconciliation_reports_problems_without_fixing_them(creator, creator_wallet, developer):
    bounty = make_submitted(creator, developer)
    call_command('reconcile_marketplace_escrow')

    # Simulate corruption that bypassed the services
    BountyEscrow.objects.filter(bounty=bounty).update(amount=999)
    with pytest.raises(Exception, match='Nothing was changed'):
        call_command('reconcile_marketplace_escrow')

    assert BountyEscrow.objects.get(bounty=bounty).amount == 999


def test_reconciliation_finds_unfunded_and_unsettled_bounties(creator, creator_wallet, developer):
    funded = make_open(creator)
    unsettled = make_open(creator)
    Bounty.objects.filter(pk=unsettled.pk).update(
        status=BountyStatus.CANCELLED, timeout_at=None, closed_at=timezone.now()
    )
    BountyEscrow.objects.filter(bounty=funded).delete()
    problems = list(find_problems())

    assert any(f'Bounty {funded.pk} is funded by status but has no escrow' in problem for problem in problems)
    assert any(f'Bounty {unsettled.pk}' in problem and 'still held' in problem for problem in problems)
    assert any('not attached to an escrow' in problem for problem in problems)
    assert any('Totals do not balance' in problem for problem in problems)


# Moderation in the Django admin


def disputed(creator, developer):
    bounty = make_submitted(creator, developer)
    return services.dispute(
        bounty_id=bounty.pk, actor=developer, request_id=uuid.uuid4(), expected_version=bounty.version, reason='Unpaid'
    )


def admin_client(user):
    client = Client()
    client.force_login(user)
    return client


def resolve_url(bounty):
    return f'/admin/marketplace/bountydispute/{bounty.dispute.pk}/resolve/'


def test_moderators_resolve_disputes_in_the_admin(creator, creator_wallet, developer, developer_wallet, moderator):
    bounty = disputed(creator, developer)
    client = admin_client(moderator)

    page = client.get(resolve_url(bounty))
    assert page.status_code == 200
    assert bounty.acceptance_criteria in page.content.decode()
    request_id = str(uuid.uuid4())
    form = {'resolution': 'release', 'reason': 'The pull request meets the criteria.', 'request_id': request_id}
    assert client.post(resolve_url(bounty), form).status_code == 302
    # Submitting the same form again changes nothing
    client.post(resolve_url(bounty), form)

    bounty.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert bounty.status == BountyStatus.COMPLETED
    assert developer_wallet.balance == 350
    assert bounty.dispute.resolution_reason == 'The pull request meets the criteria.'
    assert notifications_for(creator)[-1] == NotificationType.MARKETPLACE_DISPUTE_RESOLVED.value


def test_the_admin_requires_a_reason(creator, creator_wallet, developer, moderator):
    bounty = disputed(creator, developer)

    response = admin_client(moderator).post(
        resolve_url(bounty), {'resolution': 'refund', 'reason': '', 'request_id': str(uuid.uuid4())}
    )

    assert response.status_code == 200
    bounty.refresh_from_db()
    assert bounty.status == BountyStatus.DISPUTED


def test_staff_without_the_permission_cannot_resolve(creator, creator_wallet, developer):
    bounty = disputed(creator, developer)
    staff = make_user('helper', is_staff=True)

    response = admin_client(staff).post(
        resolve_url(bounty), {'resolution': 'refund', 'reason': 'Mine', 'request_id': str(uuid.uuid4())}
    )

    assert response.status_code == 403
    assert BountyEscrow.objects.get(bounty=bounty).status == EscrowStatus.HELD


def test_financial_records_are_read_only_in_the_admin(creator, creator_wallet, developer):
    bounty = disputed(creator, developer)
    superuser = make_user('root', is_staff=True, is_superuser=True)
    client = admin_client(superuser)

    for model in ('bounty', 'bountyescrow', 'bountyledgerentry', 'bountydispute'):
        assert client.get(f'/admin/marketplace/{model}/').status_code == 200
        assert client.get(f'/admin/marketplace/{model}/add/').status_code == 403
    assert client.get(f'/admin/marketplace/bounty/{bounty.pk}/change/').status_code == 200
    response = client.post(f'/admin/marketplace/bounty/{bounty.pk}/change/', {'status': 'completed', 'reward': 1})
    assert response.status_code == 403
    escrow = BountyEscrow.objects.get(bounty=bounty)
    assert client.post(f'/admin/marketplace/bountyescrow/{escrow.pk}/delete/', {'post': 'yes'}).status_code == 403
    bounty.refresh_from_db()
    assert (bounty.status, bounty.reward) == (BountyStatus.DISPUTED, 250)
