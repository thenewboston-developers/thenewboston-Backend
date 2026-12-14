"""Concurrent requests against a real PostgreSQL database, each on its own connection and transaction.

Requests go through the API, so they hold the same row locks for the same request transaction as in production.
"""

import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import close_old_connections, connections
from rest_framework.exceptions import ValidationError

from thenewboston.game_rewards.services import contribute
from thenewboston.marketplace.models import (
    ApplicationStatus,
    Bounty,
    BountyApplication,
    BountyEscrow,
    BountyLedgerEntry,
    BountyStatus,
    EscrowStatus,
    LedgerEntryType,
)

from .factories import (
    api_draft,
    client_for,
    escrow_total,
    make_application,
    make_assigned,
    make_draft,
    make_open,
    make_submitted,
    submission_data,
    total_supply,
)

pytestmark = pytest.mark.django_db(transaction=True)

BOUNTIES = '/api/marketplace/bounties'


def race(*actions):
    barrier = Barrier(len(actions))

    def run(callback):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return callback()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(actions)) as executor:
        futures = [executor.submit(run, callback) for callback in actions]
        return [future.result(timeout=30) for future in futures]


def post(user, path, data=None):
    return lambda: client_for(user).post(f'{BOUNTIES}/{path}', data or {}, format='json').status_code


def action(**extra):
    return {'request_id': str(uuid.uuid4()), **extra}


def test_simultaneous_acceptances_select_one_developer(creator, creator_wallet, developer, outsider):
    bounty = make_open(creator)
    applications = [make_application(bounty, developer), make_application(bounty, outsider)]

    results = race(
        *[
            post(creator, f'{bounty.pk}/applications/{application.pk}/accept', action(expected_version=bounty.version))
            for application in applications
        ]
    )

    assert sorted(results) == [200, 409]
    bounty.refresh_from_db()
    assert bounty.status == BountyStatus.IN_PROGRESS
    assert BountyApplication.objects.filter(bounty=bounty, status=ApplicationStatus.ACCEPTED).count() == 1
    assert bounty.developer_id in {application.applicant_id for application in applications}


def test_retried_approvals_pay_once(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    approval = action(expected_version=bounty.version)

    assert race(*[post(creator, f'{bounty.pk}/approve', approval) for _ in range(3)]) == [200, 200, 200]

    developer_wallet.refresh_from_db()
    assert developer_wallet.balance == 350
    assert BountyLedgerEntry.objects.filter(bounty=bounty, entry_type=LedgerEntryType.PAYOUT).count() == 1


def test_competing_approvals_pay_once(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    supply = total_supply(creator_wallet, developer_wallet)

    results = race(*[post(creator, f'{bounty.pk}/approve', action(expected_version=bounty.version)) for _ in range(4)])

    assert Counter(results) == {200: 1, 409: 3}
    developer_wallet.refresh_from_db()
    assert developer_wallet.balance == 350
    assert total_supply(creator_wallet, developer_wallet) == supply


def test_cancellation_racing_selection(creator, creator_wallet, developer, developer_wallet):
    bounty = make_open(creator)
    application = make_application(bounty, developer)
    supply = total_supply(creator_wallet, developer_wallet)

    results = race(
        post(creator, f'{bounty.pk}/cancel', action(expected_version=bounty.version)),
        post(creator, f'{bounty.pk}/applications/{application.pk}/accept', action(expected_version=bounty.version)),
    )

    assert sorted(results) == [200, 409]
    bounty.refresh_from_db()
    escrow = BountyEscrow.objects.get(bounty=bounty)
    if bounty.status == BountyStatus.CANCELLED:
        assert escrow.status == EscrowStatus.REFUNDED
        assert bounty.developer_id is None
    else:
        assert bounty.status == BountyStatus.IN_PROGRESS
        assert escrow.status == EscrowStatus.HELD
    assert total_supply(creator_wallet, developer_wallet) == supply


def test_approval_racing_a_dispute(creator, creator_wallet, developer, developer_wallet):
    bounty = make_submitted(creator, developer)
    supply = total_supply(creator_wallet, developer_wallet)

    results = race(
        post(creator, f'{bounty.pk}/approve', action(expected_version=bounty.version)),
        post(developer, f'{bounty.pk}/dispute', action(expected_version=bounty.version, reason='Waited too long')),
    )

    assert sorted(results) == [200, 409]
    bounty.refresh_from_db()
    developer_wallet.refresh_from_db()
    escrow = BountyEscrow.objects.get(bounty=bounty)
    if bounty.status == BountyStatus.COMPLETED:
        assert (escrow.status, developer_wallet.balance) == (EscrowStatus.RELEASED, 350)
    else:
        assert bounty.status == BountyStatus.DISPUTED
        assert (escrow.status, developer_wallet.balance) == (EscrowStatus.HELD, 100)
    assert total_supply(creator_wallet, developer_wallet) == supply


def test_two_bounties_cannot_spend_the_same_coins(creator, creator_wallet):
    drafts = [make_draft(creator, reward=600) for _ in range(2)]

    results = race(*[post(creator, f'{draft.pk}/publish', action(expected_version=1)) for draft in drafts])

    assert sorted(results) == [200, 400]
    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 400
    assert escrow_total() == 600
    assert Bounty.objects.filter(status=BountyStatus.OPEN).count() == 1


def test_publishing_racing_another_feature_spending_the_same_wallet(creator, creator_wallet):
    """The game fund locks the same wallet row, so only one of the two debits can use the last coins."""
    draft = make_draft(creator, reward=600)

    def donate():
        try:
            contribute(user=creator, amount=600, request_id=uuid.uuid4())
            return 'donated'
        except ValidationError:
            return 'insufficient'

    def publish():
        return 'published' if post(creator, f'{draft.pk}/publish', action(expected_version=1))() == 200 else 'refused'

    results = race(donate, publish)

    assert results.count('donated') + results.count('published') == 1
    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 400


def test_duplicate_draft_creation_returns_one_draft(creator):
    data = api_draft()

    results = race(*[lambda: client_for(creator).post(BOUNTIES, data, format='json').data['id'] for _ in range(3)])

    assert len(set(results)) == 1
    assert Bounty.objects.count() == 1


def test_selected_developer_racing_abandonment_and_submission(creator, creator_wallet, developer, developer_wallet):
    bounty = make_assigned(creator, developer)
    supply = total_supply(creator_wallet, developer_wallet)

    results = race(
        post(developer, f'{bounty.pk}/abandon', action(expected_version=bounty.version)),
        post(developer, f'{bounty.pk}/submit', action(expected_version=bounty.version, **submission_data())),
    )

    assert sorted(results) == [200, 409]
    bounty.refresh_from_db()
    assert bounty.status in (BountyStatus.CANCELLED, BountyStatus.SUBMITTED)
    assert total_supply(creator_wallet, developer_wallet) == supply
