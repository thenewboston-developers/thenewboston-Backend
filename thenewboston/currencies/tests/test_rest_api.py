import pytest
from model_bakery import baker


@pytest.mark.django_db
def test_read_currencies_as_bucky(api_client_bucky):
    url = '/api/currencies'
    response = api_client_bucky.get(url)
    assert response.status_code == 200
    assert response.json() == {'count': 0, 'next': None, 'previous': None, 'results': []}

    currencies = baker.make('currencies.Currency', logo=None, _quantity=3)
    expected_currencies = [
        {
            'id': currency.id,
            'asset_pair_id': None,
            'best_ask': None,
            'best_bid': None,
            'created_date': currency.created_date.replace(tzinfo=None).isoformat() + 'Z',
            'modified_date': currency.modified_date.replace(tzinfo=None).isoformat() + 'Z',
            'description': currency.description,
            'discord_username': currency.discord_username,
            'domain': currency.domain,
            'facebook_username': currency.facebook_username,
            'github_username': currency.github_username,
            'holder_count': 0,
            'instagram_username': currency.instagram_username,
            'last_trade_date': None,
            'linkedin_username': currency.linkedin_username,
            'logo': None,
            'pinterest_username': currency.pinterest_username,
            'price': None,
            'reddit_username': currency.reddit_username,
            'ticker': currency.ticker,
            'tiktok_username': currency.tiktok_username,
            'total_minted': 0,
            'twitch_username': currency.twitch_username,
            'user_balance': None,
            'user_reserved': 0,
            'x_username': currency.x_username,
            'youtube_username': currency.youtube_username,
            'owner': {
                'avatar': None,
                'banner': None,
                'bio': '',
                'connect_five_elo': None,
                'discord_username': currency.owner.discord_username,
                'facebook_username': currency.owner.facebook_username,
                'github_username': currency.owner.github_username,
                'id': currency.owner.id,
                'instagram_username': currency.owner.instagram_username,
                'is_staff': currency.owner.is_staff,
                'linkedin_username': currency.owner.linkedin_username,
                'pinterest_username': currency.owner.pinterest_username,
                'reddit_username': currency.owner.reddit_username,
                'tiktok_username': currency.owner.tiktok_username,
                'twitch_username': currency.owner.twitch_username,
                'username': currency.owner.username,
                'x_username': currency.owner.x_username,
                'youtube_username': currency.owner.youtube_username,
            },
        }
        for currency in currencies
    ]
    response = api_client_bucky.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data['count'] == 3
    assert data['next'] is None
    assert data['previous'] is None
    assert data['results'] == sorted(expected_currencies, key=lambda x: x['created_date'], reverse=True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('search', 'expected_ticker'),
    [('wav', 'WAVE'), ('lunar', 'MOON'), ('ocean', 'WAVE'), ('DMIT', 'TREE')],
)
def test_read_currencies_search_filter(api_client_bucky, bucky, dmitry, search, expected_ticker):
    url = '/api/currencies'
    baker.make(
        'currencies.Currency',
        description='Space currency',
        domain='lunar.example',
        logo=None,
        owner=bucky,
        ticker='MOON',
    )
    baker.make(
        'currencies.Currency',
        description='Ocean currency',
        domain='sea.example',
        logo=None,
        owner=bucky,
        ticker='WAVE',
    )
    baker.make(
        'currencies.Currency',
        description='Forest currency',
        domain='forest.example',
        logo=None,
        owner=dmitry,
        ticker='TREE',
    )

    response = api_client_bucky.get(url, {'search': search})
    assert response.status_code == 200
    data = response.json()

    assert data['count'] == 1
    assert data['results'][0]['ticker'] == expected_ticker
