from uuid import uuid4

import pytest
from model_bakery import baker

from thenewboston.direct_messages.services import new_conversation


@pytest.mark.django_db
def test_read_wallets_as_bucky(api_client_bucky):
    url = '/api/wallets'
    response = api_client_bucky.get(url)
    assert response.status_code == 200
    assert response.json() == {'count': 0, 'next': None, 'previous': None, 'results': []}


@pytest.mark.django_db
def test_read_wallets_are_ordered_by_currency_ticker_then_id(api_client_bucky, bucky):
    aaa_currency = baker.make('currencies.Currency', domain='aaa.example', owner=bucky, ticker='AAA')
    mmm_currency = baker.make('currencies.Currency', domain='mmm.example', owner=bucky, ticker='MMM')
    zzz_currency = baker.make('currencies.Currency', domain='zzz.example', owner=bucky, ticker='ZZZ')
    aaa_wallet = baker.make('wallets.Wallet', balance=333, currency=aaa_currency, owner=bucky)
    mmm_wallet = baker.make('wallets.Wallet', balance=111, currency=mmm_currency, owner=bucky)
    zzz_wallet = baker.make('wallets.Wallet', balance=222, currency=zzz_currency, owner=bucky)

    response = api_client_bucky.get('/api/wallets')
    assert response.status_code == 200
    data = response.json()
    result_ids = [wallet['id'] for wallet in data['results']]

    assert data['count'] == 3
    assert result_ids == [aaa_wallet.id, mmm_wallet.id, zzz_wallet.id]


@pytest.mark.django_db
def test_read_wallets_search_filter_by_ticker_and_domain(api_client_bucky, bucky):
    alpha_currency = baker.make('currencies.Currency', domain='alpha.example', owner=bucky, ticker='ALPHA')
    beta_currency = baker.make('currencies.Currency', domain='beta.example', owner=bucky, ticker='BETA')
    baker.make('wallets.Wallet', balance=100, currency=alpha_currency, owner=bucky)
    baker.make('wallets.Wallet', balance=200, currency=beta_currency, owner=bucky)

    ticker_response = api_client_bucky.get('/api/wallets?search=alp')
    assert ticker_response.status_code == 200
    ticker_data = ticker_response.json()
    assert ticker_data['count'] == 1
    assert ticker_data['results'][0]['currency']['ticker'] == 'ALPHA'

    domain_response = api_client_bucky.get('/api/wallets?search=beta.ex')
    assert domain_response.status_code == 200
    domain_data = domain_response.json()
    assert domain_data['count'] == 1
    assert domain_data['results'][0]['currency']['ticker'] == 'BETA'


@pytest.mark.django_db
def test_read_wallets_search_whitespace_returns_unfiltered_results(api_client_bucky, bucky):
    baker.make(
        'wallets.Wallet', currency__domain='moon.example', currency__owner=bucky, currency__ticker='MOON', owner=bucky
    )
    baker.make(
        'wallets.Wallet', currency__domain='star.example', currency__owner=bucky, currency__ticker='STAR', owner=bucky
    )

    response = api_client_bucky.get('/api/wallets?search=   ')
    assert response.status_code == 200
    data = response.json()
    assert data['count'] == 2
    assert len(data['results']) == 2


@pytest.mark.django_db
def test_read_wallets_pagination_respects_page_size(api_client_bucky, bucky):
    for index in range(15):
        baker.make(
            'wallets.Wallet',
            balance=index,
            currency__domain=f'currency-{index}.example',
            currency__owner=bucky,
            currency__ticker=f'C{index:04d}',
            owner=bucky,
        )

    response_page_1 = api_client_bucky.get('/api/wallets?page_size=12&page=1')
    response_page_2 = api_client_bucky.get('/api/wallets?page_size=12&page=2')

    assert response_page_1.status_code == 200
    assert response_page_2.status_code == 200

    page_1_data = response_page_1.json()
    page_2_data = response_page_2.json()

    assert page_1_data['count'] == 15
    assert len(page_1_data['results']) == 12
    assert len(page_2_data['results']) == 3


def make_transfers(bucky, currency):
    """One transfer of every kind: 1 and 2 are sent by bucky, 4 and 8 are received by bucky"""
    other = baker.make('users.User')
    baker.make('social.Post', owner=bucky, recipient=other, price_amount=1, price_currency=currency)
    baker.make(
        'social.Comment',
        owner=bucky,
        post=baker.make('social.Post', owner=other),
        price_amount=2,
        price_currency=currency,
    )
    baker.make('social.Post', owner=other, recipient=bucky, price_amount=4, price_currency=currency)
    baker.make(
        'social.Comment',
        owner=other,
        post=baker.make('social.Post', owner=bucky),
        price_amount=8,
        price_currency=currency,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    'direction, expected_amounts',
    [
        (None, {-1, -2, 4, 8}),
        ('', {-1, -2, 4, 8}),
        ('received', {4, 8}),
        ('sent', {-1, -2}),
    ],
)
def test_read_transfers_direction_filter(api_client_bucky, bucky, direction, expected_amounts):
    currency = baker.make('currencies.Currency')
    make_transfers(bucky, currency)
    # Transfers of another currency never appear
    make_transfers(bucky, baker.make('currencies.Currency'))

    params = {'currency': currency.id}
    if direction is not None:
        params['direction'] = direction

    response = api_client_bucky.get('/api/transfers', params)

    assert response.status_code == 200
    data = response.json()
    assert data['count'] == len(expected_amounts)
    assert {row['amount'] for row in data['results']} == expected_amounts


@pytest.mark.django_db
def test_direct_message_transfers_are_private_and_filtered(api_client_bucky, bucky, dmitry):
    currency = baker.make('currencies.Currency')
    conversation = new_conversation(dmitry, bucky)
    conversation.save()
    unrelated = new_conversation(dmitry, baker.make('users.User'))
    unrelated.save()

    def make_message(thread, sender, coin):
        return baker.make(
            'direct_messages.DirectMessage',
            client_id=uuid4(),
            content='A private note',
            conversation=thread,
            sender=sender,
            price_amount=12,
            price_currency=coin,
        )

    sent = make_message(conversation, bucky, currency)
    received = make_message(conversation, dmitry, currency)
    make_message(unrelated, dmitry, currency)
    make_message(conversation, dmitry, baker.make('currencies.Currency'))

    for direction, expected in [
        ('', [(received.pk, 12), (sent.pk, -12)]),
        ('sent', [(sent.pk, -12)]),
        ('received', [(received.pk, 12)]),
    ]:
        response = api_client_bucky.get('/api/transfers', {'currency': currency.pk, 'direction': direction})
        assert response.status_code == 200
        assert b'A private note' not in response.content
        rows = response.json()['results']
        assert [(row['direct_message_id'], row['amount']) for row in rows] == expected
        assert all(row['counterparty']['id'] == dmitry.pk for row in rows)


@pytest.mark.django_db
def test_read_transfers_direction_filter_rejects_unknown_direction(api_client_bucky):
    currency = baker.make('currencies.Currency')

    response = api_client_bucky.get('/api/transfers', {'currency': currency.id, 'direction': 'sideways'})

    assert response.status_code == 400
    assert response.json() == {'error': 'direction must be "received" or "sent"'}
