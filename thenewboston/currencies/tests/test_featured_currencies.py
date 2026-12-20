from importlib import import_module

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from model_bakery import baker

from thenewboston.currencies.models import MAX_FEATURED_CURRENCIES, FeaturedCurrency

from .test_currency_list_stats import make_currency

URL = '/api/featured-currencies'

feature_currencies = import_module(
    'thenewboston.currencies.migrations.0010_feature_bnsi_eye_and_beep'
).feature_currencies


def feature(currency, **kwargs):
    return FeaturedCurrency.objects.create(currency=currency, **kwargs)


def read_tickers(api_client):
    response = api_client.get(URL)
    assert response.status_code == 200
    return [featured_currency['currency']['ticker'] for featured_currency in response.json()]


@pytest.mark.django_db
def test_featured_currencies_come_in_their_order_with_their_words_and_figures(
    api_client, authenticated_api_client, bucky, tnb_currency
):
    moon = make_currency('MOON', holders=(40, 5), minted=(100, 250), price=7, tnb_currency=tnb_currency)
    wave = make_currency('WAVE', tnb_currency=tnb_currency)
    make_currency('PLAIN', tnb_currency=tnb_currency)
    baker.make('wallets.Wallet', balance=12, currency=moon, owner=bucky)
    feature(wave, position=2)
    feature(
        moon,
        accent_color='#d4ed92',
        description='Fly me to the moon.',
        headline='Your MOON. A real rock.',
        link_label='Shop rocks',
        link_url='https://example.com/shop',
        note='Pickup only on the moon.',
        position=1,
    )

    response = authenticated_api_client.get(URL)
    assert response.status_code == 200
    first, second = response.json()

    assert {key: value for key, value in first.items() if key not in ('currency', 'id')} == {
        'accent_color': '#d4ed92',
        'description': 'Fly me to the moon.',
        'headline': 'Your MOON. A real rock.',
        'link_label': 'Shop rocks',
        'link_url': 'https://example.com/shop',
        'note': 'Pickup only on the moon.',
        'position': 1,
    }
    # The same figures the list of currencies has, including what the member holds
    assert {key: first['currency'][key] for key in ('holder_count', 'price', 'ticker', 'total_minted')} == {
        'holder_count': 3,
        'price': 7,
        'ticker': 'MOON',
        'total_minted': 350,
    }
    assert first['currency']['owner']['id'] == moon.owner_id
    assert first['currency']['user_balance'] == 12

    # Nothing but the currency was chosen: the page falls back on the ticker and the description of the currency
    assert second['currency']['ticker'] == 'WAVE'
    assert {second[key] for key in ('accent_color', 'description', 'headline', 'link_label', 'link_url', 'note')} == {
        ''
    }

    # A visitor gets the same currencies, without a balance
    response = api_client.get(URL)
    assert response.status_code == 200
    assert [featured_currency['currency']['user_balance'] for featured_currency in response.json()] == [None, None]


@pytest.mark.django_db
def test_featured_currencies_leave_out_the_ones_that_are_switched_off(api_client):
    feature(make_currency('LAST'), position=5)
    feature(make_currency('OFF'), is_active=False, position=1)
    feature(make_currency('FIRST'), position=1)
    # Equal positions keep the order the currencies were featured in
    feature(make_currency('NEXT'), position=1)

    assert read_tickers(api_client) == ['FIRST', 'NEXT', 'LAST']


@pytest.mark.django_db
def test_featured_currencies_stop_at_what_the_showcase_has_room_for(api_client):
    for index in range(MAX_FEATURED_CURRENCIES + 2):
        feature(make_currency(f'F{"ABCDEFGHIJ"[index]}'), position=index)

    assert read_tickers(api_client) == [f'F{letter}' for letter in 'ABCDEFGHIJ'[:MAX_FEATURED_CURRENCIES]]


@pytest.mark.django_db
def test_no_featured_currencies_is_an_empty_list(api_client):
    make_currency('PLAIN')

    assert read_tickers(api_client) == []


@pytest.mark.django_db
@pytest.mark.parametrize('row_count', [1, 4])
def test_featured_currencies_have_a_constant_query_count(
    authenticated_api_client, django_assert_num_queries, row_count
):
    for index in range(row_count):
        owner = baker.make('users.User')
        if index % 2 == 0:
            baker.make('connect_five.ConnectFiveStats', user=owner, elo=1200 + index)
        feature(make_currency(f'Q{"ABCD"[index]}', holders=(1,), owner=owner), position=index)

    # The request savepoints, the featured currencies and their currencies with figures and owners
    with django_assert_num_queries(4):
        response = authenticated_api_client.get(URL)

    assert response.status_code == 200
    assert len(response.json()) == row_count


@pytest.mark.django_db
def test_featured_currencies_cannot_be_written_through_the_api(api_client_bucky_staff):
    currency = make_currency('MOON')

    assert api_client_bucky_staff.post(URL, {'currency': currency.id}).status_code == 405
    assert not FeaturedCurrency.objects.exists()


@pytest.mark.django_db
def test_a_currency_is_featured_once_and_leaves_the_showcase_with_the_currency():
    currency = make_currency('MOON')
    feature(currency)

    with pytest.raises(ValidationError):
        FeaturedCurrency(currency=currency).full_clean()

    currency.delete()
    assert not FeaturedCurrency.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    'values',
    [
        {'accent_color': 'green'},
        {'accent_color': '#fff'},
        {'link_label': 'Shop'},
        {'link_url': 'https://example.com'},
        {'link_label': 'Shop', 'link_url': 'javascript:alert(1)'},
        {'link_label': 'Shop', 'link_url': 'ftp://example.com/shop'},
    ],
)
def test_featured_currency_refuses_colors_and_buttons_the_page_cannot_show(values):
    with pytest.raises(ValidationError):
        FeaturedCurrency(currency=make_currency('MOON'), **values).full_clean()


@pytest.mark.django_db
def test_featured_currency_accepts_a_color_and_a_whole_button():
    featured_currency = FeaturedCurrency(
        accent_color='#D4ed92', currency=make_currency('MOON'), link_label='Shop', link_url='https://example.com/shop'
    )

    featured_currency.full_clean()
    assert str(featured_currency) == 'MOON (position 0)'


@pytest.mark.django_db
def test_the_first_showcase_features_the_currencies_that_exist(api_client):
    make_currency('BEEP')
    make_currency('BNSI')
    make_currency('OTHER')

    feature_currencies(apps, None)
    # Running it again changes nothing
    feature_currencies(apps, None)

    assert read_tickers(api_client) == ['BNSI', 'BEEP']
    bnsi = FeaturedCurrency.objects.get(currency__ticker='BNSI')
    assert (bnsi.headline, bnsi.link_url, bnsi.position) == (
        'Your BNSI. A real bonsai.',
        'https://thenewbonsai.com/shop',
        1,
    )
    assert FeaturedCurrency.objects.get(currency__ticker='BEEP').position == 3
    # What the first showcase says passes the checks of the admin
    for featured_currency in FeaturedCurrency.objects.all():
        featured_currency.full_clean(validate_unique=False)
