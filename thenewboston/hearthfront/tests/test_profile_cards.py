"""Public inventory uses current ownership without exposing active battle state."""

import json
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from thenewboston.hearthfront import catalog, profiles, services
from thenewboston.hearthfront.models import Card, Listing, Match
from thenewboston.hearthfront.tests.test_profiles import player

pytestmark = pytest.mark.django_db


def owned_card(owner, definition_id='gary-the-gnome', **kwargs):
    return Card.objects.create(owner=owner, definition_id=definition_id, **kwargs)


def save_deck(owner, card_ids):
    owner.deck = card_ids
    owner.save(update_fields=['deck'])


def test_public_collection_uses_current_ownership_instance_stats_and_listing_flags():
    owner = player('Collector', 1)
    buyer = player('Buyer', 2)
    trained = owned_card(owner, health=2, xp=24, matches=19, wins=12)
    listed = owned_card(owner, 'ward')
    protected = owned_card(owner, 'steve-the-goose', starter=True, health=0)
    cancelled = owned_card(owner, 'rage-brew')
    sold = owned_card(buyer, health=1)
    dead = owned_card(owner, health=0, destroyed_at=timezone.now())
    foreign = owned_card(buyer, 'kevin')
    Listing.objects.create(card=listed, seller=owner, price=12)
    Listing.objects.create(card=cancelled, seller=owner, price=10, status='cancelled')
    Listing.objects.create(card=sold, seller=owner, buyer=buyer, price=20, status='sold')
    save_deck(owner, [str(trained.id).upper(), str(protected.id), str(sold.id), str(dead.id)])

    response = Client().get('/api/hearthfront/profiles/Collector/collection')
    assert response.status_code == 200
    data = response.json()
    assert (data['count'], data['page'], data['pages']) == (4, 1, 1)
    by_id = {card['id']: card for card in data['results']}
    assert set(by_id) == {str(card.id) for card in (trained, listed, protected, cancelled)}
    assert by_id[str(trained.id)] == {**services.card_json(trained), 'listed': False, 'in_deck': True}
    assert by_id[str(trained.id)]['level'] == 5
    assert by_id[str(trained.id)]['battles'] == 19
    assert by_id[str(trained.id)]['wins'] == 12
    assert by_id[str(listed.id)] == {**services.card_json(listed), 'listed': True, 'in_deck': False}
    assert by_id[str(protected.id)]['starter'] and by_id[str(protected.id)]['health'] == 1
    assert not by_id[str(cancelled.id)]['listed']
    assert all(str(card.id) not in by_id for card in (sold, dead, foreign))
    buyer_cards = Client().get('/api/hearthfront/profiles/Buyer/collection').json()['results']
    assert {card['id'] for card in buyer_cards} == {str(sold.id), str(foreign.id)}
    assert all(not card['listed'] for card in buyer_cards)


def test_public_deck_preserves_saved_order_deduplicates_and_ignores_stale_entries():
    owner = player('Deckkeeper', 1)
    other = player('Other', 2)
    first = owned_card(owner, health=2, xp=8, matches=7, wins=4)
    second = owned_card(owner, 'healing-potion')
    dead_starter = owned_card(owner, 'steve-the-goose', starter=True, health=0)
    omitted = owned_card(owner, 'ward')
    destroyed = owned_card(owner, destroyed_at=timezone.now())
    sold = owned_card(other, 'kevin')
    Listing.objects.create(card=second, seller=owner, price=10)
    saved = [
        str(second.id).upper(),
        'invalid-uuid',
        None,
        {'id': str(omitted.id)},
        [],
        True,
        42,
        str(sold.id),
        str(first.id),
        '{' + str(second.id) + '}',
        str(uuid4()),
        str(destroyed.id),
        str(dead_starter.id),
    ]
    save_deck(owner, saved)

    response = Client().get('/api/hearthfront/profiles/Deckkeeper/deck')
    assert response.status_code == 200
    data = response.json()
    assert data == {
        'cards': [
            {**services.card_json(second), 'listed': True, 'in_deck': True},
            {**services.card_json(first), 'listed': False, 'in_deck': True},
            {**services.card_json(dead_starter), 'listed': False, 'in_deck': True},
        ],
        'capacity': catalog.DECK_SIZE,
    }
    owner.refresh_from_db()
    assert owner.deck == saved


@pytest.mark.parametrize('saved', [{'id': 'not-a-list'}, 'not-a-list', 17, True])
def test_malformed_legacy_saved_deck_is_empty_without_mutating_it(saved):
    owner = player('Legacy', 1)
    owned_card(owner)
    save_deck(owner, saved)
    client = Client()
    assert client.get('/api/hearthfront/profiles/Legacy/deck').json() == {'cards': [], 'capacity': 24}
    assert client.get('/api/hearthfront/profiles/Legacy/collection').json()['results'][0]['in_deck'] is False
    owner.refresh_from_db()
    assert owner.deck == saved


def test_collection_paginates_24_cards_in_stable_order_without_listing_n_plus_one(django_assert_num_queries):
    owner = player('LotsOfCards', 1)
    cards = [owned_card(owner) for _ in range(50)]
    for card in cards[::2]:
        Listing.objects.create(card=card, seller=owner, price=10)
    # A tie on creation time must still have an unambiguous order across pages.
    Card.objects.filter(owner=owner).update(created_at=timezone.now())
    save_deck(owner, [str(card.id) for card in cards[:24]])
    with django_assert_num_queries(3):
        first = profiles.public_collection('LotsOfCards')
    with django_assert_num_queries(3):
        second = profiles.public_collection('LotsOfCards', 2)
    third = profiles.public_collection('LotsOfCards', 3)
    assert (first['count'], first['page'], first['pages']) == (50, 1, 3)
    assert [len(page['results']) for page in (first, second, third)] == [24, 24, 2]
    results = first['results'] + second['results'] + third['results']
    assert [card['id'] for card in results] == sorted(str(card.id) for card in cards)
    assert sum(card['listed'] for card in results) == 25
    assert sum(card['in_deck'] for card in results) == 24
    assert profiles.public_collection('LotsOfCards', 4) == {'results': [], 'count': 50, 'page': 4, 'pages': 3}
    with django_assert_num_queries(2):
        deck = profiles.public_deck('LotsOfCards')
    assert len(deck['cards']) == 24


def test_public_cards_never_read_or_serialize_private_match_or_player_fields():
    owner = player('InBattle', 1)
    first, second = owned_card(owner), owned_card(owner, 'ward')
    save_deck(owner, [str(second.id), str(first.id)])
    Match.objects.create(
        player=owner,
        deadline=timezone.now(),
        state={
            'sides': {'player': {'hand': ['SECRET-HAND'], 'deck': [str(first.id), str(second.id)]}},
            'log': ['SECRET-LOG'],
        },
        ai_plan={'orders': 'SECRET-AI-PLAN'},
        draft_plan={'orders': 'SECRET-DRAFT-PLAN'},
    )
    with CaptureQueriesContext(connection) as queries:
        responses = [Client().get(f'/api/hearthfront/profiles/InBattle/{kind}') for kind in ('collection', 'deck')]
    assert all(response.status_code == 200 for response in responses)
    assert not any('hearthfront_match' in query['sql'].lower() for query in queries)
    serialized = json.dumps([response.json() for response in responses])
    assert 'SECRET' not in serialized and 'PRIVATE' not in serialized
    assert 'encrypted_signing_key' not in serialized and 'account_number' not in serialized
    assert [card['id'] for card in responses[1].json()['cards']] == [str(second.id), str(first.id)]
    assert Client().get('/api/hearthfront/matches/current').status_code == 401


@pytest.mark.parametrize('page', ['0', '-1', '1.5', 'nope', 'true', '1000001', '9999999999', ''])
def test_public_collection_rejects_invalid_pages(page):
    player('Pagekeeper', 1)
    response = Client().get('/api/hearthfront/profiles/Pagekeeper/collection', {'page': page})
    assert response.status_code == 400 and 'error' in response.json()


@pytest.mark.parametrize('kind', ['collection', 'deck'])
def test_public_inventory_missing_invalid_and_empty_profiles(kind):
    client = Client()
    assert client.get(f'/api/hearthfront/profiles/Missing/{kind}').status_code == 404
    assert client.get(f'/api/hearthfront/profiles/%00/{kind}').status_code == 400
    player('Empty', 1)
    response = client.get(f'/api/hearthfront/profiles/Empty/{kind}')
    assert response.status_code == 200
    assert response.json() == (
        {'results': [], 'count': 0, 'page': 1, 'pages': 1} if kind == 'collection' else {'cards': [], 'capacity': 24}
    )
    assert (
        client.post(f'/api/hearthfront/profiles/Empty/{kind}', {}, content_type='application/json').status_code == 405
    )
