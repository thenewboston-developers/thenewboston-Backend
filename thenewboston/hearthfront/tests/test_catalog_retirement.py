"""Retired cards leave new play while old copies and battles stay readable."""

import random
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.models import Card, Listing, Match, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle, deck


def test_active_pool_excludes_kevin_and_preserves_the_original_starter_set():
    assert 'kevin' not in catalog.CARD_DEFINITIONS
    assert 'kevin' not in catalog.CHARACTER_IDS
    assert len(catalog.edition_character_ids('hearthlands')) == 29
    assert len(catalog.edition_definition_ids('hearthlands')) == 40
    assert len(catalog.pack_definition_ids('hearthlands')) == 32
    assert {card['definition_id'] for card in catalog.serialize_catalog()} == set(catalog.CARD_DEFINITIONS)
    assert catalog.STARTER_IDS == (
        'gary-the-gnome',
        'steve-the-goose',
        'megan-the-archer',
        'old-man-dale-the-druid',
        'big-doug-the-innkeeper',
        'brenda-and-her-cow',
        'frank-the-dwarf',
        'tiffany-the-fire-witch',
        'marcus-the-tidecaller',
        'priya-the-storm-shaman',
        'bruce-the-bear',
        'howard-the-tax-collector',
    )
    cards = catalog.starter_cards()
    assert len(cards) == 24 and all(card['starter'] for card in cards)


def test_new_ai_and_player_decks_only_accept_active_definitions():
    rng = random.Random(7)
    with patch.object(rng, 'sample', wraps=rng.sample) as sample:
        opponent = engine.generate_opponent_cards(rng)
    assert 'kevin' not in sample.call_args.args[0]
    assert len(opponent) == 24
    assert all(card['definition_id'] in catalog.CARD_DEFINITIONS for card in opponent)
    cards = deck()
    cards[-1] = catalog.make_card('kevin', card_id='old-kevin')
    with pytest.raises(engine.PlanError, match='Unknown card definition'):
        engine.new_match(cards)


@pytest.mark.django_db
def test_pack_selection_and_catalog_endpoint_never_offer_retired_definitions():
    player = create_player('active-packs', 'Fresh!Decks!31249')
    services.grant_coins(player.user.username, 100, reason='Pack test')
    with patch('thenewboston.hearthfront.services.secrets.SystemRandom') as source:
        source.return_value.choices.side_effect = lambda definitions, **kwargs: definitions[: kwargs['k']]
        result = services.buy_pack(player)
    offered = source.return_value.choices.call_args.args[0]
    assert {card['definition_id'] for card in offered} == set(catalog.pack_definition_ids('hearthlands'))
    assert not any(card.get('craft_only') for card in offered)
    assert len(result['cards']) == 5
    assert all(card['definition_id'] != 'kevin' for card in result['cards'])
    response = Client().get('/api/hearthfront/catalog')
    assert response.status_code == 200
    assert {card['definition_id'] for card in response.json()['cards']} == set(catalog.CARD_DEFINITIONS)


@pytest.mark.django_db
def test_legacy_collection_preserves_copy_records_but_new_decks_reject_it():
    player = create_player('legacy-owner', 'Legacy!Collection!81923')
    services.grant_coins(player.user.username, 75, reason='Existing balance')
    legacy = Card.objects.create(owner=player, definition_id='kevin', health=5, xp=15, matches=12, wins=7)
    original = Card.objects.filter(pk=legacy.pk).values().get()
    original_deck = list(player.deck)
    serialized = next(card for card in services.collection(player) if card['id'] == str(legacy.id))
    assert serialized['name'] == 'Kevin' and serialized['definition_id'] == 'kevin'
    assert (serialized['health'], serialized['xp'], serialized['battles'], serialized['wins']) == (9, 15, 12, 7)
    assert serialized['level'] == 4 and serialized['starter'] is False
    with pytest.raises(services.GameError, match='retired'):
        services.save_deck(player, original_deck[:-1] + [str(legacy.id)])
    player.refresh_from_db()
    player.account.refresh_from_db()
    assert player.deck == original_deck and player.account.balance == 75
    assert Card.objects.filter(pk=legacy.pk).values().get() == original
    # Existing saved decks are repaired with protected starters before battle,
    # while an explicit attempt to save a retired card remains invalid above.
    player.deck = original_deck[:-1] + [str(legacy.id)]
    player.save(update_fields=['deck'])
    services.start_match(player)
    player.refresh_from_db()
    assert player.deck == original_deck
    assert player.deck_refill['removed_cards'] == [{'id': str(legacy.id), 'name': 'Unavailable card'}]
    assert Match.objects.filter(player=player, status='active').exists()


@pytest.mark.django_db
def test_retired_market_offers_cannot_be_created_displayed_or_bought():
    seller = create_player('legacy-seller', 'Stone!Castle!91734')
    buyer = create_player('legacy-buyer', 'Strong!Castle!12834')
    services.grant_coins(buyer.user.username, 500, reason='Existing funds')
    legacy = Card.objects.create(owner=seller, definition_id='kevin', health=7)
    with pytest.raises(services.GameError, match='Retired cards'):
        services.list_card(seller, legacy.id, 200)
    old_listing = Listing.objects.create(card=legacy, seller=seller, price=200)
    active_card = Card.objects.create(owner=seller, definition_id='linda-the-lich', health=6)
    active_listing = services.list_card(seller, active_card.id, 200)
    client = Client()
    client.force_login(buyer.user)
    listed_ids = {listing['id'] for listing in client.get('/api/hearthfront/listings').json()['listings']}
    assert listed_ids == {active_listing['id']}
    with pytest.raises(services.GameError, match='retired'):
        services.buy_listing(buyer, old_listing.id)
    legacy.refresh_from_db()
    old_listing.refresh_from_db()
    buyer.account.refresh_from_db()
    seller.account.refresh_from_db()
    assert legacy.owner_id == seller.id and old_listing.status == 'active'
    assert buyer.account.balance == 500 and seller.account.balance == 0
    assert not WalletEvent.objects.filter(kind__in=['market_buy', 'market_sale']).exists()
    # Existing owners can still close obsolete offers; reads never modify them.
    services.cancel_listing(seller, old_listing.id)
    old_listing.refresh_from_db()
    assert old_listing.status == 'cancelled'


@pytest.mark.django_db
def test_preexisting_battle_with_kevin_resolves_and_persists_progress_normally():
    player = create_player('legacy-battle', 'Ancient!Tower!19473')
    legacy = Card.objects.create(owner=player, definition_id='kevin', health=7, xp=2)
    state = battle()
    state['sides']['player']['lanes'][0] = services.card_json(legacy)
    state['sides']['opponent']['fort'] = 6
    original = deepcopy(state)
    match = Match.objects.create(
        player=player,
        state=state,
        card_ids=[str(legacy.id)],
        ai_plan={},
        deadline=timezone.now() + timedelta(minutes=3),
    )
    assert services.match_json(match)['sides']['player']['lanes'][0]['name'] == 'Kevin'
    assert match.state == original
    result = services.submit_plan(player, match.id, {'round': 8, 'orders': {str(legacy.id): 'attack'}})
    assert result['status'] == 'finished' and result['winner'] == 'player'
    assert result['replay']['cards'][str(legacy.id)]['name'] == 'Kevin'
    legacy.refresh_from_db()
    assert legacy.xp == 4 and legacy.matches == 1 and legacy.wins == 1
    assert legacy.destroyed_at is None and legacy.owner_id == player.id
    match.refresh_from_db()
    assert services.match_json(match)['sides']['player']['lanes'][0]['name'] == 'Kevin'
