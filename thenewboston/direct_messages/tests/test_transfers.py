from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from rest_framework.test import APIClient

from thenewboston.direct_messages.consumers import DirectMessageConsumer
from thenewboston.direct_messages.models import Conversation, DirectMessage, DirectMessageBlock
from thenewboston.social.models import Post
from thenewboston.wallets.consumers import WalletConsumer
from thenewboston.wallets.models import Wallet


def url(user):
    return f'/api/conversations/{user.pk}/messages'


@pytest.fixture
def transfer(bucky_tnb_wallet):
    return {'client_id': str(uuid4()), 'price_amount': 25, 'price_currency': bucky_tnb_wallet.currency_id}


@pytest.mark.django_db
def test_coins_and_note_are_private_to_the_conversation(
    authenticated_api_client, dmitry_api_client, bucky, dmitry, transfer, django_capture_on_commit_callbacks, settings
):
    settings.USE_ON_COMMIT_HOOK = True
    with (
        patch.object(DirectMessageConsumer, 'stream') as messages,
        patch.object(WalletConsumer, 'stream_wallet') as wallets,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = authenticated_api_client.post(url(dmitry), {**transfer, 'content': 'Thanks!'})
        messages.assert_not_called()
        wallets.assert_not_called()

    assert response.status_code == 201
    message = response.data['message']
    assert message['content'] == 'Thanks!'
    assert message['price_amount'] == 25
    assert message['price_currency']['id'] == transfer['price_currency']
    assert message['price_currency']['ticker'] == 'TNB'
    assert not Post.objects.exists()
    assert Wallet.objects.get(owner=bucky).balance == 975
    assert Wallet.objects.get(owner=dmitry, currency_id=transfer['price_currency']).balance == 25

    assert {call.args[0] for call in messages.call_args_list} == {bucky.pk, dmitry.pk}
    for call in messages.call_args_list:
        assert call.args[1]['message'] == message
    updates = [call.kwargs['wallet_data'] for call in wallets.call_args_list]
    assert {update['owner']: update['balance'] for update in updates} == {bucky.pk: 975, dmitry.pk: 25}
    assert dmitry_api_client.get(url(bucky)).data['results'] == [message]
    assert dmitry_api_client.get('/api/conversations').data['results'][0]['last_message'] == message


@pytest.mark.django_db
def test_retry_of_a_coin_only_message_even_after_spending_the_full_balance(
    authenticated_api_client, bucky_tnb_wallet, dmitry, dmitry_tnb_wallet, transfer
):
    transfer['price_amount'] = bucky_tnb_wallet.balance

    first = authenticated_api_client.post(url(dmitry), transfer)
    retry = authenticated_api_client.post(url(dmitry), transfer)

    assert first.status_code == 201
    assert first.data['message']['content'] == ''
    assert retry.status_code == 200
    assert retry.data['message'] == first.data['message']
    bucky_tnb_wallet.refresh_from_db()
    dmitry_tnb_wallet.refresh_from_db()
    assert (bucky_tnb_wallet.balance, dmitry_tnb_wallet.balance) == (0, 2_000)
    assert DirectMessage.objects.count() == 1
    assert Conversation.objects.get().get_unread_count(dmitry.pk) == 1


@pytest.mark.django_db
def test_transfer_cannot_be_changed_deleted_or_reused(authenticated_api_client, bucky, dmitry, transfer):
    first = authenticated_api_client.post(url(dmitry), {**transfer, 'content': 'Lunch'})
    message_url = f'{url(dmitry)}/{first.data["message"]["id"]}'

    assert authenticated_api_client.patch(message_url, {'content': 'Dinner'}).status_code == 403
    assert authenticated_api_client.delete(message_url).status_code == 403
    changed = authenticated_api_client.post(url(dmitry), {**transfer, 'content': 'Lunch', 'price_amount': 50})

    assert changed.status_code == 400
    assert DirectMessage.objects.get().content == 'Lunch'
    assert Wallet.objects.get(owner=bucky).balance == 975
    assert Wallet.objects.get(owner=dmitry).balance == 25


@pytest.mark.django_db
@pytest.mark.parametrize('missing', ('price_amount', 'price_currency', 'client_id'))
def test_partial_transfer_does_not_fall_back_to_a_text_message(authenticated_api_client, dmitry, transfer, missing):
    del transfer[missing]

    response = authenticated_api_client.post(url(dmitry), {**transfer, 'content': 'Thanks!'})

    assert response.status_code == 400
    assert not Conversation.objects.exists()
    assert Wallet.objects.get().balance == 1_000


@pytest.mark.django_db
@pytest.mark.parametrize('amount', (-1, 0, 1.5, 2**53, 1_001))
def test_invalid_or_unfunded_transfer_leaves_no_trace(authenticated_api_client, dmitry, transfer, amount):
    response = authenticated_api_client.post(url(dmitry), {**transfer, 'price_amount': amount})

    assert response.status_code == 400
    assert not Conversation.objects.exists()
    assert Wallet.objects.get().balance == 1_000


@pytest.mark.django_db
def test_cannot_spend_from_another_members_wallet(authenticated_api_client, dmitry, dmitry_yyy_wallet, transfer):
    transfer['price_currency'] = dmitry_yyy_wallet.currency_id

    response = authenticated_api_client.post(url(dmitry), transfer)

    assert response.status_code == 400
    assert not Conversation.objects.exists()
    assert list(Wallet.objects.values_list('balance', flat=True)) == [1_000, 1_000]


@pytest.mark.django_db
def test_saved_messages_cannot_transfer_coins(authenticated_api_client, bucky, transfer):
    response = authenticated_api_client.post(url(bucky), {**transfer, 'content': 'Note to self'})

    assert response.status_code == 400
    assert not Conversation.objects.exists()
    assert Wallet.objects.get().balance == 1_000


@pytest.mark.django_db
def test_transfer_requires_its_own_id_and_an_active_recipient(authenticated_api_client, dmitry, transfer):
    path = url(dmitry)
    text = {'client_id': transfer['client_id'], 'content': 'Hello'}
    assert authenticated_api_client.post(path, text).status_code == 201
    assert authenticated_api_client.post(path, transfer).status_code == 400
    dmitry.is_active = False
    dmitry.save(update_fields=['is_active'])
    assert authenticated_api_client.post(path, {**transfer, 'client_id': str(uuid4())}).status_code == 404
    assert DirectMessage.objects.get().price_amount is None
    assert Wallet.objects.get().balance == 1_000


@pytest.mark.django_db
def test_block_stops_the_transfer_before_any_coins_move(authenticated_api_client, bucky, dmitry, transfer):
    DirectMessageBlock.objects.create(blocker=dmitry, blocked=bucky)

    response = authenticated_api_client.post(url(dmitry), transfer)

    assert response.status_code == 403
    assert not Conversation.objects.exists()
    assert Wallet.objects.get().balance == 1_000


@pytest.mark.django_db
def test_failed_inbox_update_rolls_back_the_transfer(authenticated_api_client, bucky, dmitry, transfer, write):
    original = write(bucky, dmitry)

    with (
        patch.object(Conversation, 'save', side_effect=RuntimeError('Inbox update failed')),
        pytest.raises(RuntimeError, match='Inbox update failed'),
    ):
        authenticated_api_client.post(url(dmitry), transfer)

    assert DirectMessage.objects.get() == original
    assert Wallet.objects.get().balance == 1_000


def race_transfers(sender_id, *requests):
    barrier = Barrier(len(requests))

    def send(path, data):
        close_old_connections()
        try:
            client = APIClient()
            client.force_authenticate(get_user_model().objects.get(pk=sender_id))
            barrier.wait(timeout=10)
            return client.post(path, data, format='json').status_code
        finally:
            connections.close_all()

    with (
        patch.object(DirectMessageConsumer, 'stream'),
        patch.object(Wallet, 'stream'),
        ThreadPoolExecutor(max_workers=len(requests)) as executor,
    ):
        futures = [executor.submit(send, path, data) for path, data in requests]
        return [future.result(timeout=20) for future in futures]


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL row locks')
@pytest.mark.django_db(transaction=True)
def test_simultaneous_retries_of_the_first_message_pay_once(bucky, dmitry, transfer):
    request = (url(dmitry), transfer)

    assert sorted(race_transfers(bucky.pk, request, request)) == [200, 201]
    assert DirectMessage.objects.count() == 1
    assert Conversation.objects.get().get_unread_count(dmitry.pk) == 1
    assert Wallet.objects.get(owner=bucky).balance == 975
    assert Wallet.objects.get(owner=dmitry).balance == 25


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL row locks')
@pytest.mark.django_db(transaction=True)
def test_separate_conversations_cannot_spend_the_same_coins(bucky, dmitry, make_member, transfer):
    other = make_member()
    transfer['price_amount'] = 600
    requests = (url(dmitry), transfer), (url(other), {**transfer, 'client_id': str(uuid4())})

    statuses = race_transfers(bucky.pk, *requests)

    assert sorted(statuses) == [201, 400]
    recipient = (dmitry, other)[statuses.index(201)]
    assert DirectMessage.objects.get().price_amount == 600
    assert Conversation.objects.get().get_other_user_id(bucky.pk) == recipient.pk
    assert dict(Wallet.objects.values_list('owner_id', 'balance')) == {bucky.pk: 400, recipient.pk: 600}
