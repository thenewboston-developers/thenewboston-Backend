"""Builders for marketplace tests. Bounties are always created through the services, like in production."""

import uuid
from datetime import timedelta

from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from thenewboston.marketplace import services
from thenewboston.marketplace.models import BountyEscrow, BountyLedgerEntry, EscrowStatus

PASSWORD_HASH = 'pbkdf2_sha256$600000$xtoVMXq0IfPVEH9OUp5zsL$QCNMq3hD+3vRP641TsIilSmOf4agkjOx/VHTbH6nU0o='


def make_user(username, **kwargs):
    return baker.make('users.User', username=username, password=PASSWORD_HASH, **kwargs)


def client_for(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def draft_data(**overrides):
    return {
        'title': 'Add dark mode to the wallet page',
        'description': 'The wallet page ignores the **theme**.',
        'acceptance_criteria': '- Follows the theme\n- Has tests',
        'additional_instructions': '',
        'category': 'frontend',
        'difficulty': 'intermediate',
        'skills': ['react', 'typescript'],
        'repository_url': 'https://github.com/thenewboston-developers/thenewboston-Frontend',
        'issue_url': '',
        'reward': 250,
        'application_deadline': timezone.now() + timedelta(days=7),
        'work_duration_days': 10,
        **overrides,
    }


def api_draft(**overrides):
    data = draft_data(**overrides)
    data['application_deadline'] = data['application_deadline'].isoformat()
    return {'request_id': str(uuid.uuid4()), **data}


def make_draft(creator, **overrides):
    return services.create_draft(actor=creator, request_id=uuid.uuid4(), data=draft_data(**overrides))


def make_open(creator, **overrides):
    bounty = make_draft(creator, **overrides)
    return services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)


def make_application(bounty, applicant, **overrides):
    data = {'proposal': 'I have built this before.', 'experience': '', 'links': [], 'estimated_days': 5, **overrides}
    return services.apply(bounty_id=bounty.pk, actor=applicant, request_id=uuid.uuid4(), data=data)


def make_assigned(creator, developer, **overrides):
    bounty = make_open(creator, **overrides)
    application = make_application(bounty, developer)
    return services.accept_application(
        bounty_id=bounty.pk,
        application_id=application.pk,
        actor=creator,
        request_id=uuid.uuid4(),
        expected_version=bounty.version,
    )


def submission_data(**overrides):
    return {
        'summary': 'Implemented the theme switch.',
        'pull_request_url': 'https://github.com/thenewboston-developers/thenewboston-Frontend/pull/1',
        'deliverable_urls': [],
        'testing_notes': 'npm test',
        'instructions': '',
        **overrides,
    }


def make_submitted(creator, developer, **overrides):
    bounty = make_assigned(creator, developer, **overrides)
    return services.submit_work(
        bounty_id=bounty.pk,
        actor=developer,
        request_id=uuid.uuid4(),
        expected_version=bounty.version,
        data=submission_data(),
    )


def escrow_total():
    """TNB the marketplace holds right now."""
    return sum(BountyEscrow.objects.filter(status=EscrowStatus.HELD).values_list('amount', flat=True))


def total_supply(*wallets):
    """Coins in the given wallets plus everything in escrow. Marketplace operations must keep this constant."""
    for wallet in wallets:
        wallet.refresh_from_db()
    return sum(wallet.balance for wallet in wallets) + escrow_total()


def ledger_types(bounty):
    return list(BountyLedgerEntry.objects.filter(bounty=bounty).order_by('id').values_list('entry_type', flat=True))
