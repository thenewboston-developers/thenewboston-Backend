"""The reference scenarios, run end to end through the API: a paid bounty and a refunded one.

1. The creator starts with 1,000 TNB and the developer with 100 TNB.
2. The creator publishes a 250 TNB bounty: the creator has 750 and escrow holds 250.
3. The developer applies, is selected, submits; the creator approves.
4. The creator still has 750, the developer has 350 and escrow holds nothing.
5. Approving again changes nothing, and the total across both wallets and escrow is still 1,100.
"""

import uuid

from django.core.management import call_command

from thenewboston.marketplace.models import BountyStatus, EscrowStatus

from .factories import api_draft, client_for, escrow_total, submission_data, total_supply


def action(**extra):
    return {'request_id': str(uuid.uuid4()), **extra}


def test_end_to_end_payment_through_the_api(creator, creator_wallet, developer, developer_wallet):
    """The reference scenario: 1,000 and 100 TNB, a 250 TNB bounty, and nothing created or destroyed."""
    creator_wallet.balance = 1000
    creator_wallet.save()
    supply = total_supply(creator_wallet, developer_wallet)
    assert supply == 1100
    creator_api, developer_api = client_for(creator), client_for(developer)

    response = creator_api.post('/api/marketplace/bounties', api_draft(reward=250), format='json')
    assert response.status_code == 201, response.data
    bounty_id, version = response.data['id'], response.data['version']

    response = creator_api.post(
        f'/api/marketplace/bounties/{bounty_id}/publish', action(expected_version=version), format='json'
    )
    assert response.status_code == 200, response.data
    assert response.data['escrow'] == {**response.data['escrow'], 'amount': 250, 'outstanding_amount': 250}
    creator_wallet.refresh_from_db()
    assert creator_wallet.balance == 750
    assert escrow_total() == 250
    assert total_supply(creator_wallet, developer_wallet) == supply

    response = developer_api.post(
        f'/api/marketplace/bounties/{bounty_id}/apply',
        action(proposal='I will do it', estimated_days=3, links=['https://github.com/dmitry']),
        format='json',
    )
    assert response.status_code == 201, response.data
    application_id = response.data['id']

    version = creator_api.get(f'/api/marketplace/bounties/{bounty_id}').data['version']
    response = creator_api.post(
        f'/api/marketplace/bounties/{bounty_id}/applications/{application_id}/accept',
        action(expected_version=version),
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['status'] == BountyStatus.IN_PROGRESS
    assert total_supply(creator_wallet, developer_wallet) == supply

    response = developer_api.post(
        f'/api/marketplace/bounties/{bounty_id}/submit',
        action(expected_version=response.data['version'], **submission_data()),
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['status'] == BountyStatus.SUBMITTED

    approval = action(expected_version=response.data['version'])
    response = creator_api.post(f'/api/marketplace/bounties/{bounty_id}/approve', approval, format='json')
    assert response.status_code == 200, response.data
    assert response.data['status'] == BountyStatus.COMPLETED
    assert response.data['escrow']['status'] == EscrowStatus.RELEASED
    creator_wallet.refresh_from_db()
    developer_wallet.refresh_from_db()
    assert (creator_wallet.balance, developer_wallet.balance, escrow_total()) == (750, 350, 0)

    # Repeating the approval, as a retry or as a new request, changes nothing
    assert (
        creator_api.post(f'/api/marketplace/bounties/{bounty_id}/approve', approval, format='json').status_code == 200
    )
    repeated = creator_api.post(
        f'/api/marketplace/bounties/{bounty_id}/approve',
        action(expected_version=approval['expected_version']),
        format='json',
    )
    assert repeated.status_code == 409
    assert (creator_wallet.balance, developer_wallet.balance) == (750, 350)
    assert total_supply(creator_wallet, developer_wallet) == supply == 1100
    call_command('reconcile_marketplace_escrow')


def test_cancellation_refund_through_the_api(creator, creator_wallet, developer_wallet):
    supply = total_supply(creator_wallet, developer_wallet)
    creator_api = client_for(creator)

    bounty = creator_api.post('/api/marketplace/bounties', api_draft(reward=400), format='json').data
    bounty = creator_api.post(
        f'/api/marketplace/bounties/{bounty["id"]}/publish', action(expected_version=bounty['version']), format='json'
    ).data
    creator_wallet.refresh_from_db()
    assert (creator_wallet.balance, escrow_total()) == (600, 400)

    cancellation = action(expected_version=bounty['version'], reason='No longer needed')
    response = creator_api.post(f'/api/marketplace/bounties/{bounty["id"]}/cancel', cancellation, format='json')
    assert response.status_code == 200, response.data
    assert response.data['status'] == BountyStatus.CANCELLED
    assert response.data['escrow']['status'] == EscrowStatus.REFUNDED
    # A retried cancellation does not refund twice
    assert (
        creator_api.post(f'/api/marketplace/bounties/{bounty["id"]}/cancel', cancellation, format='json').status_code
        == 200
    )

    creator_wallet.refresh_from_db()
    assert (creator_wallet.balance, escrow_total()) == (1000, 0)
    assert total_supply(creator_wallet, developer_wallet) == supply
    call_command('reconcile_marketplace_escrow')
