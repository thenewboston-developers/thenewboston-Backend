import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import engine, services
from thenewboston.hearthfront.models import Card, GameTransfer, Match, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def reset_cache():
    cache.clear()


@pytest.fixture
def player():
    return create_player('deckmaster', 'Forts!Are!Fun!482')


@pytest.fixture
def other():
    return create_player('challenger', 'Forts!Are!Fun!593')


@pytest.fixture
def client(player):
    client = Client()
    client.force_login(player.user)
    return client


def post(client, path, data=None):
    return client.post('/api/hearthfront/' + path, data=json.dumps(data or {}), content_type='application/json')


def test_authentication_and_ownership(client, player, other):
    assert Client().get('/api/hearthfront/me').status_code == 401
    assert post(client, 'listings', {'card_id': str(other.cards.first().id), 'price': 10}).status_code == 404
    response = post(client, 'admin/grant', {'username': player.user.username, 'amount': 100})
    assert response.status_code == 403
    assert player.account.balance == 0


def test_pack_spends_game_coins_once(client, player):
    services.grant_coins(player.user.username, 100, reason='Seed test pack')
    response = post(client, 'packs')
    assert response.status_code == 200, response.content
    assert len(response.json()['cards']) == 5
    player.account.refresh_from_db()
    assert player.account.balance == 0
    assert player.cards.count() == 29
    assert post(client, 'packs').status_code == 409
    assert WalletEvent.objects.filter(player=player, kind='pack').count() == 1


def test_deck_validation(client, player, other):
    def put(ids):
        return client.put('/api/hearthfront/deck', data=json.dumps({'card_ids': ids}), content_type='application/json')

    assert put(player.deck).status_code == 200
    assert put(player.deck[:-1]).status_code == 400
    assert put(player.deck[:-1] + [player.deck[0]]).status_code == 400
    assert put(player.deck[:-1] + [str(other.cards.first().id)]).status_code == 400
    Card.objects.create(owner=player, definition_id='gary-the-gnome', health=3)
    gary = list(player.cards.filter(definition_id='gary-the-gnome').values_list('id', flat=True))
    ids = [str(x) for x in gary] + [value for value in player.deck if value not in {str(x) for x in gary}][:21]
    assert put(ids).status_code == 400


def test_market_sale_fee_card_record_and_no_repeat(player, other):
    card = Card.objects.create(owner=player, definition_id='frank-the-dwarf', health=3, xp=8, matches=5, wins=2)
    listing = services.list_card(player, str(card.id), 21)
    services.grant_coins(other.user.username, 21, reason='Market buyer seed')
    result = services.buy_listing(other, listing['id'])
    assert result['fee'] == 2
    card.refresh_from_db()
    player.account.refresh_from_db()
    other.account.refresh_from_db()
    assert (card.owner, card.health, card.xp, card.matches, card.wins) == (other, 3, 8, 5, 2)
    assert player.account.balance == 19
    assert other.account.balance == 0
    with pytest.raises(services.GameError):
        services.buy_listing(other, listing['id'])
    assert WalletEvent.objects.filter(kind='market_sale').count() == 1


def test_starters_not_tradeable_and_external_healing_removed(client, player):
    starter = player.cards.filter(definition_id='gary-the-gnome').first()
    assert post(client, 'listings', {'card_id': str(starter.id), 'price': 10}).status_code == 400
    starter.health = 1
    starter.save()
    services.grant_coins(player.user.username, 100, reason='Balance unchanged by retired healing route')
    assert post(client, 'heal', {'card_id': str(starter.id)}).status_code == 404
    player.account.refresh_from_db()
    assert player.account.balance == 100
    assert not WalletEvent.objects.filter(player=player, kind='heal').exists()
    assert 'heal_cost_per_hp' not in services.me(player)['settings']


def test_wallet_transfer_records_game_ledger_and_incoming_balance(client, player, other):
    services.grant_coins(player.user.username, 100, reason='Transfer seed')
    response = post(client, 'wallet/transfer', {'recipient': other.account_id, 'amount': 20})
    assert response.status_code == 200, response.content
    data = response.json()['block']
    assert 'signature' not in data
    player.account.refresh_from_db()
    other.account.refresh_from_db()
    assert player.account.balance == 100 - 20 - data['transaction_fee']
    assert other.account.balance == 20
    assert GameTransfer.objects.filter(id=data['id']).count() == 1
    assert any(event['kind'] == 'transfer_in' for event in services.wallet(other)['events'])
    assert GameTransfer.objects.filter(pk=data['id']).exists()
    assert 'battle_receipt' not in data


def test_wallet_orders_transfers_by_receipt_time(player, other):
    from uuid import UUID

    for i in range(101):
        GameTransfer.objects.create(
            id=UUID(int=1000 - i),
            sender_id=other.account_id,
            recipient_id=player.account_id,
            amount=i + 1,
            transaction_fee=1,
        )
    events = services.wallet(player)['events']
    assert len(events) == 100
    assert events[0]['amount'] == 101
    assert events[-1]['amount'] == 2


def test_wallet_request_id_prevents_duplicate_payment(client, player, other):
    from uuid import uuid4

    services.grant_coins(player.user.username, 100, reason='Idempotent transfer seed')
    data = {'recipient': other.account_id, 'amount': 20, 'request_id': str(uuid4())}
    original = post(client, 'wallet/transfer', data)
    assert original.status_code == 200
    replay = post(client, 'wallet/transfer', data)
    assert replay.status_code == 200
    assert replay.json()['replayed'] is True
    assert replay.json()['account']['balance'] == original.json()['account']['balance']
    assert GameTransfer.objects.filter(sender=player.account_id).count() == 1
    data['amount'] = 21
    assert post(client, 'wallet/transfer', data).status_code == 409
    other.account.refresh_from_db()
    assert other.account.balance == 20


@pytest.mark.parametrize('bad', [-1, 0, 0.5, True, '100', None, 10**40])
def test_invalid_amounts(client, other, bad):
    assert post(client, 'wallet/transfer', {'recipient': other.account_id, 'amount': bad}).status_code == 400


@pytest.mark.parametrize(
    'path,data', [('listings', {'card_id': 'bad', 'price': 10}), ('listings/no/buy', {}), ('matches/bad/plan', {})]
)
def test_invalid_ids_are_client_errors(client, path, data):
    assert post(client, path, data).status_code == 400


def test_match_hidden_information_locking_stale_round_and_concede(client, player, other):
    response = post(client, 'matches')
    assert response.status_code == 200, response.content
    state = response.json()
    assert state['round'] == 1
    opponent = state['sides']['opponent']
    assert 'hand' not in opponent and 'deck' not in opponent
    assert 'ai_plan' not in state
    assert post(client, 'matches').status_code == 409
    assert post(client, 'listings', {'card_id': player.deck[0], 'price': 10}).status_code == 409
    foreign = Client()
    foreign.force_login(other.user)
    assert foreign.get(f'/api/hearthfront/matches/{state["id"]}').status_code == 404
    assert post(client, f'matches/{state["id"]}/plan', {'round': 0}).status_code == 409
    advance = post(client, f'matches/{state["id"]}/plan', {'round': 1})
    assert advance.status_code == 200, advance.content
    assert advance.json()['round'] == 2
    assert post(client, f'matches/{state["id"]}/plan', {'round': 1}).status_code == 409
    ended = post(client, f'matches/{state["id"]}/concede')
    assert ended.json()['status'] == 'finished'
    assert all(card.xp == 0 for card in player.cards.all())
    assert player.cards.filter(destroyed_at__isnull=True).count() == 24


def test_saved_draft_resolves_after_server_deadline(client, player):
    match = post(client, 'matches').json()
    response = post(client, f'matches/{match["id"]}/draft', {'round': 1})
    assert response.status_code == 200
    Match.objects.filter(pk=match['id']).update(deadline=timezone.now() - timedelta(seconds=1))
    response = post(
        client, f'matches/{match["id"]}/plan', {'round': 1, 'placements': [{'card_id': 'forged', 'lane': 0}]}
    )
    assert response.status_code == 200
    assert response.json()['round'] == 2
    assert 'notice' in response.json()
    assert Match.objects.get(pk=match['id']).state['round'] == 2


def test_ai_only_receives_public_view(player):
    original = engine.heuristic_plan
    with patch('thenewboston.hearthfront.services.engine.heuristic_plan', wraps=original) as mocked:
        services.start_match(player)
    ai_input = mocked.call_args.args[0]
    assert 'hand' not in ai_input['sides']['player']
    assert 'deck' not in ai_input['sides']['player']
    assert len(ai_input['sides']['opponent']['hand']) == 4


def test_match_history_scoped_to_player(client, player, other):
    own = services.start_match(player)
    services.start_match(other)
    services.concede_match(player, own['id'])
    history = client.get('/api/hearthfront/matches').json()['matches']
    assert len(history) == 1
    assert history[0]['id'] == own['id']
    assert history[0]['status'] == 'finished'
    assert history[0]['winner'] == 'opponent'


def test_concede_resolves_expired_round_first(player):
    state = services.start_match(player)
    Match.objects.filter(pk=state['id']).update(deadline=timezone.now() - timedelta(seconds=1))
    result = services.concede_match(player, state['id'])
    assert result['round'] == 2
    assert result['status'] == 'finished'


def test_characters_stay_owned_and_items_consumed_after_round(player):
    mortal = Card.objects.create(owner=player, definition_id='steve-the-goose', health=1)
    potion = Card.objects.create(owner=player, definition_id='healing-potion', health=1)
    state = engine.new_match([services.card_json(card) for card in services.validate_deck(player, player.deck)])
    board = state['sides']['player']
    board['fallen'] = [services.card_json(mortal)]
    board['fallen'][0]['health'] = 0
    board['spent'] = [services.card_json(potion)]
    state['destroyed_ids'] = [str(mortal.id)]
    state['consumed_ids'] = [str(potion.id)]
    match = Match.objects.create(player=player, state=state, deadline=timezone.now(), card_ids=player.deck)
    services.apply_match_updates(match)
    mortal.refresh_from_db()
    potion.refresh_from_db()
    assert mortal.destroyed_at is None
    assert mortal.health == services.card_json(mortal)['max_health']
    assert potion.destroyed_at is not None
    assert str(mortal.id) in {card['id'] for card in services.collection(player)}
    assert match.state['sides']['player']['fallen'][0]['health'] == 0


def test_admin_grant_is_audited(client, player):
    player.user.is_staff = player.user.is_superuser = True
    player.user.save()
    response = post(
        client, 'admin/grant', {'username': player.user.username, 'amount': 42, 'reason': 'First manual mint'}
    )
    assert response.status_code == 200, response.content
    event = WalletEvent.objects.get(kind='admin_grant')
    assert event.actor == player.user and event.amount == 42


@pytest.mark.django_db(transaction=True)
def test_tick_matches_continues_after_failed_match(player, other):
    first, second = services.start_match(player), services.start_match(other)
    Match.objects.all().update(deadline=timezone.now() - timedelta(seconds=1))
    original = services.get_match

    def fail_first(candidate, match_id):
        if candidate.pk == player.pk:
            raise RuntimeError('Simulated failure')
        return original(candidate, match_id)

    with patch('thenewboston.hearthfront.tasks.get_match', side_effect=fail_first):
        call_command('tick_matches')
    assert Match.objects.get(pk=first['id']).state['round'] == 1
    assert Match.objects.get(pk=second['id']).state['round'] == 2
