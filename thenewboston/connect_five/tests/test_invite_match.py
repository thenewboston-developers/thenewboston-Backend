from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from thenewboston.connect_five.enums import ChallengeStatus, EscrowStatus
from thenewboston.connect_five.models import ConnectFiveEscrow, ConnectFiveLedgerEntry, ConnectFiveStats
from thenewboston.connect_five.services.challenge import start_invite_match
from thenewboston.notifications.models import Notification
from thenewboston.wallets.models import Wallet


@pytest.mark.django_db
def test_free_invite_can_finish_without_wallets(bucky, dmitry, tnb_currency, django_capture_on_commit_callbacks):
    with (
        patch('thenewboston.connect_five.services.streaming.ConnectFiveConsumer.stream_challenge') as challenges,
        patch('thenewboston.connect_five.services.streaming.ConnectFivePublicConsumer.stream_match') as matches,
        django_capture_on_commit_callbacks(execute=True),
    ):
        match = start_invite_match(
            host=bucky, opponent=dmitry, request=SimpleNamespace(user=dmitry), time_limit_seconds=900
        )
        challenges.assert_not_called()
        matches.assert_not_called()

    assert challenges.call_count == matches.call_count == 1
    assert challenges.call_args.kwargs['challenge_data']['status'] == ChallengeStatus.ACCEPTED
    assert matches.call_args.kwargs['match_data']['your_side'] is None
    assert not Notification.objects.exists()

    client = APIClient()
    client.force_authenticate(dmitry)
    url = f'/api/connect-five/matches/{match.id}'
    purchase = client.post(f'{url}/purchase', {'special_type': 'H2', 'quantity': 1}, format='json')
    assert purchase.status_code == 400
    assert purchase.data['detail']['message'] == 'Max spend exceeded.'
    response = client.post(f'{url}/resign', {}, format='json')
    assert response.status_code == 200, response.data
    assert response.data['winner'] == bucky.pk
    assert ConnectFiveStats.objects.get(user=bucky).wins == 1
    assert ConnectFiveEscrow.objects.get(challenge=match.challenge).status == EscrowStatus.SETTLED
    assert not ConnectFiveLedgerEntry.objects.exists()
    assert not Wallet.objects.exists()
