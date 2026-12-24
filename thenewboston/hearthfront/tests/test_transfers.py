"""Hearthfront transfers conserve game coins and remain isolated from site wallets."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import services
from thenewboston.hearthfront.models import Account, GameTransfer, PlayerImage, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player, jwt_client

pytestmark = pytest.mark.django_db


@pytest.fixture
def players():
    cache.clear()
    sender = create_player('sender', 'Castle!Coins!982541')
    recipient = create_player('Recipient', 'Castle!Coins!754123')
    services.grant_coins(sender.user.username, 1000)
    return sender, recipient


@pytest.fixture
def client(players):
    return jwt_client(players[0].user)


def transfer(client, **data):
    return client.post('/api/hearthfront/wallet/transfer', json.dumps(data), content_type='application/json')


def history(username, page=1):
    return Client().get(f'/api/hearthfront/profiles/{username}/transfers', {'page': page})


def test_username_transfer_charges_fee_and_retries_once(client, players):
    sender, recipient = players
    request_id = str(uuid4())
    response = transfer(client, recipient_username='Recipient', amount=20, request_id=request_id)
    assert response.status_code == 200, response.content
    block = response.json()['block']
    assert block['recipient'] == recipient.account_id
    assert block['sender'] == sender.account_id
    assert 'signature' not in block
    assert block['transaction_fee'] == 1
    sender.account.refresh_from_db()
    recipient.account.refresh_from_db()
    assert sender.account.balance == 1000 - 20 - block['transaction_fee']
    assert recipient.account.balance == 20
    retried = transfer(client, recipient_username='Recipient', amount=20, request_id=request_id)
    assert retried.json()['replayed'] is True
    assert retried.json()['block'] == block
    account_retry = transfer(client, recipient=recipient.account_id.upper(), amount=20, request_id=request_id)
    assert account_retry.json()['replayed'] is True
    assert GameTransfer.objects.count() == 1
    assert transfer(client, recipient_username='Recipient', amount=21, request_id=request_id).status_code == 409
    third = create_player('Third')
    assert transfer(client, recipient_username=third.user.username, amount=20, request_id=request_id).status_code == 409
    assert services.wallet(sender)['transaction_fee'] == block['transaction_fee']


def test_case_distinct_usernames_are_never_fuzzily_resolved(client, players):
    _, recipient = players
    lowercase = create_player('recipient')
    result = transfer(client, recipient_username='recipient', amount=12)
    assert result.status_code == 200
    assert result.json()['block']['recipient'] == lowercase.account_id
    assert transfer(client, recipient_username='RECIPIENT', amount=12).status_code == 404
    recipient.account.refresh_from_db()
    assert recipient.account.balance == 0


@pytest.mark.parametrize(
    'name', ['', 'missing', ' Recipient', 'Recipient ', 'x' * 151, True, 4, [], {}, '\ud800', 'Reci\x00pient']
)
def test_invalid_or_unmatched_usernames_cannot_move_coins(client, players, name):
    response = transfer(client, recipient_username=name, amount=20)
    assert response.status_code == (404 if name == 'missing' else 400)
    assert not GameTransfer.objects.exists()
    assert services.me(players[0])['account']['balance'] == 1000


def test_ambiguous_address_modes_and_self_transfers_fail(client, players):
    sender, recipient = players
    payloads = [
        {'recipient': recipient.account_id, 'recipient_username': 'Recipient'},
        {'recipient': '', 'recipient_username': 'Recipient'},
        {'recipient_username': sender.user.username},
        {'recipient': sender.account_id},
        {'recipient': sender.account_id.upper()},
        {},
    ]
    for payload in payloads:
        assert transfer(client, amount=20, **payload).status_code == 400
    assert not GameTransfer.objects.exists()
    assert services.me(sender)['account']['balance'] == 1000


def test_public_history_contains_transfers_without_pack_or_grant_activity(client, players):
    sender, recipient = players
    sent = transfer(client, recipient_username='Recipient', amount=20).json()['block']
    services.grant_coins(recipient.user.username, 10)
    received = services.transfer_coins(recipient, recipient_username=sender.user.username, amount=7)['block']
    WalletEvent.objects.create(player=sender, amount=7, kind='transfer_in', reference=received['id'])
    services.buy_pack(sender)
    result = history(sender.user.username)
    assert result.status_code == 200
    data = result.json()
    assert set(data) == {'results', 'count', 'page', 'pages'}
    assert (data['count'], data['page'], data['pages']) == (2, 1, 1)
    incoming, outgoing = data['results']
    assert incoming == {
        'id': received['id'],
        'direction': 'received',
        'amount': 7,
        'fee': received['transaction_fee'],
        'created_at': GameTransfer.objects.get(pk=received['id']).created_at.isoformat(),
        'counterparty': {
            'username': recipient.user.username,
            'avatar_url': None,
            'account_number': recipient.account_id,
        },
    }
    assert outgoing['id'] == sent['id']
    assert outgoing['direction'] == 'sent'
    assert outgoing['counterparty']['username'] == recipient.user.username
    reverse = history(recipient.user.username).json()['results'][-1]
    assert reverse['id'] == sent['id']
    assert reverse['direction'] == 'received'
    assert reverse['amount'] == 20
    assert reverse['counterparty']['username'] == sender.user.username
    assert all(key not in result.content.decode() for key in ('encrypted_signing_key', 'signature', 'password'))


def test_public_history_paginates_in_timestamp_order_without_duplicates(players):
    sender, recipient = players
    base_time = timezone.now() - timedelta(days=1)
    for index in range(53):
        transaction = GameTransfer.objects.create(
            id=UUID(int=1000 - index),
            sender=sender.account,
            recipient=recipient.account,
            amount=index + 1,
            transaction_fee=1,
        )
        GameTransfer.objects.filter(pk=transaction.pk).update(created_at=base_time + timedelta(seconds=index))
    pages = [history(sender.user.username, page).json() for page in (1, 2, 3)]
    assert [len(page['results']) for page in pages] == [25, 25, 3]
    assert all(page['count'] == 53 and page['pages'] == 3 for page in pages)
    rows = [row for page in pages for row in page['results']]
    assert [row['amount'] for row in rows] == list(range(53, 0, -1))
    assert len({row['id'] for row in rows}) == 53
    assert history(sender.user.username, 4).json() == {'results': [], 'count': 53, 'page': 4, 'pages': 3}


def test_counterparty_avatar_uses_current_public_image_version(client, players):
    sender, recipient = players
    transfer(client, recipient_username=recipient.user.username, amount=5)
    avatar = PlayerImage.objects.create(player=recipient, kind='avatar', content=b'test-avatar', width=1, height=1)
    counterpart = history(sender.user.username).json()['results'][0]['counterparty']
    assert (
        counterpart['avatar_url'] == f'http://testserver/api/hearthfront/media/{recipient.pk}/avatar/{avatar.version}'
    )
    avatar.version = uuid4()
    avatar.save(update_fields=['version'])
    current = history(sender.user.username).json()['results'][0]['counterparty']
    assert current['avatar_url'] == f'http://testserver/api/hearthfront/media/{recipient.pk}/avatar/{avatar.version}'
    assert current['avatar_url'] != counterpart['avatar_url']


@pytest.mark.parametrize('page', ['0', '-1', '1.5', 'abc', '', '1000001', 'true', '1e2'])
def test_bad_history_pages_are_client_errors(players, page):
    assert history(players[0].user.username, page).status_code == 400


def test_unknown_profile_history_is_not_found(players):
    assert history('missing').status_code == 404


def test_invalid_profile_username_is_rejected_before_database_lookup(players):
    assert history('invalid%00name').status_code == 400


def test_public_transfer_id_cannot_be_replayed_by_another_player(client, players):
    sender, recipient = players
    request_id = str(uuid4())
    assert (
        transfer(client, recipient_username=recipient.user.username, amount=20, request_id=request_id).status_code
        == 200
    )
    response = transfer(
        jwt_client(recipient.user), recipient_username=sender.user.username, amount=20, request_id=request_id
    )
    assert response.status_code == 409
    assert GameTransfer.objects.count() == 1
    assert services.me(recipient)['account']['balance'] == 20


def test_username_transfer_requires_authentication_and_session_csrf(players):
    sender, _ = players
    assert transfer(Client(), recipient_username='Recipient', amount=20).status_code == 401
    session_client = Client(enforce_csrf_checks=True)
    session_client.force_login(sender.user)
    assert transfer(session_client, recipient_username='Recipient', amount=20).status_code == 403
    response = transfer(jwt_client(sender.user, enforce_csrf_checks=True), recipient_username='Recipient', amount=20)
    assert response.status_code == 200


def test_insufficient_balance_or_unknown_account_cannot_create_transfer(client, players):
    sender, recipient = players
    assert transfer(client, recipient_username=recipient.user.username, amount=1000).status_code == 409
    assert transfer(client, recipient='0' * 64, amount=1).status_code == 404
    assert not GameTransfer.objects.exists()
    assert services.me(sender)['account']['balance'] == 1000
    assert services.me(recipient)['account']['balance'] == 0


def run_parallel(operations):
    if connection.vendor != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks.')
    barrier = Barrier(len(operations))

    def run(operation):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return operation()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


@pytest.mark.django_db(transaction=True)
def test_parallel_username_retries_charge_exactly_once(players):
    sender, recipient = players
    request_id = str(uuid4())
    results = run_parallel(
        [
            lambda: services.transfer_coins(sender, amount=20, request_id=request_id, recipient_username='Recipient'),
            lambda: services.transfer_coins(sender, amount=20, request_id=request_id, recipient_username='Recipient'),
        ]
    )
    assert sorted(result['replayed'] for result in results) == [False, True]
    assert GameTransfer.objects.count() == 1
    sender.account.refresh_from_db()
    recipient.account.refresh_from_db()
    assert sender.account.balance == 979
    assert recipient.account.balance == 20


@pytest.mark.django_db(transaction=True)
def test_opposing_transfers_use_consistent_locks_and_conserve_balance(players):
    sender, recipient = players
    services.grant_coins(recipient.user.username, 100)
    run_parallel(
        [
            lambda: services.transfer_coins(sender, recipient_username=recipient.user.username, amount=20),
            lambda: services.transfer_coins(recipient, recipient_username=sender.user.username, amount=10),
        ]
    )
    assert GameTransfer.objects.count() == 2
    assert services.me(sender)['account']['balance'] == 989
    assert services.me(recipient)['account']['balance'] == 109
    assert sum(Account.objects.values_list('balance', flat=True)) == 1098


@pytest.mark.django_db(transaction=True)
def test_parallel_distinct_payments_cannot_overdraw(players):
    sender, recipient = players

    def send():
        try:
            services.transfer_coins(sender, recipient_username=recipient.user.username, amount=600)
            return 'sent'
        except services.GameError:
            return 'rejected'

    assert sorted(run_parallel([send, send])) == ['rejected', 'sent']
    assert GameTransfer.objects.count() == 1
    assert services.me(sender)['account']['balance'] == 399
    assert services.me(recipient)['account']['balance'] == 600
