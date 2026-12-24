from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from thenewboston.hearthfront import engine, services
from thenewboston.hearthfront.models import Card, ChapterProgress, Listing, Match, PlayerCrest, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle

pytestmark = pytest.mark.django_db(transaction=True)


def race(operations):
    barrier = Barrier(len(operations))

    def execute(operation):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            operation()
            return 'success'
        except services.GameError:
            return 'rejected'
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(execute, operations))


@pytest.fixture(autouse=True)
def postgres_only():
    if connection.vendor != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks; run with the PostgreSQL test settings.')


def test_parallel_pack_spends_cannot_overdraw():
    player = create_player('pack-racer', 'deliberately-long-password42!')
    services.grant_coins(player.user.username, services.rules()['pack_cost'])
    outcomes = race([lambda: services.buy_pack(player), lambda: services.buy_pack(player)])
    assert sorted(outcomes) == ['rejected', 'success']
    player.account.refresh_from_db()
    assert player.account.balance == 0
    assert Card.objects.filter(owner=player, starter=False).count() == services.rules()['pack_size']


def test_listing_can_only_be_sold_once():
    seller = create_player('seller-racer', 'deliberately-long-password42!')
    buyers = [create_player(f'buyer-racer-{i}', 'deliberately-long-password42!') for i in range(2)]
    for buyer in buyers:
        services.grant_coins(buyer.user.username, 100)
    card = Card.objects.create(owner=seller, definition_id='gary-the-gnome', health=3, xp=8, matches=10, wins=5)
    listing = services.list_card(seller, str(card.id), 100)
    outcomes = race(
        [
            lambda: services.buy_listing(buyers[0], listing['id']),
            lambda: services.buy_listing(buyers[1], listing['id']),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    card.refresh_from_db()
    assert card.owner_id in [buyer.pk for buyer in buyers]
    assert (card.xp, card.matches, card.wins) == (8, 10, 5)
    seller.account.refresh_from_db()
    assert seller.account.balance == 95
    assert Listing.objects.filter(status='sold').count() == 1
    assert sum(services.me(buyer)['account']['balance'] for buyer in buyers) == 100


def test_parallel_start_cannot_lock_same_cards_twice():
    player = create_player('match-racer', 'deliberately-long-password42!')
    outcomes = race([lambda: services.start_match(player), lambda: services.start_match(player)])
    assert sorted(outcomes) == ['rejected', 'success']
    assert Match.objects.filter(player=player, status='active').count() == 1


def test_parallel_chapter_start_cannot_create_two_stage_matches():
    player = create_player('chapter-racer', 'deliberately-long-password42!')
    outcomes = race(
        [
            lambda: services.start_match(player, 'oddwick', 1),
            lambda: services.start_match(player, 'oddwick', 1),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    assert Match.objects.filter(player=player, chapter_id='oddwick', stage_number=1).count() == 1


def test_two_timeout_readers_grant_final_crest_and_victory_reward_only_once():
    player = create_player('crest-racer', 'deliberately-long-password42!')
    ChapterProgress.objects.create(player=player, edition_id='oddwick', completed_stages=4)
    started = services.start_match(player, 'oddwick', 5)
    match = Match.objects.get(pk=started['id'])
    gary = player.cards.filter(definition_id='gary-the-gnome').first()
    state = battle()
    state['boss'] = match.state['boss']
    state['sides']['player']['lanes'][0] = services.card_json(gary)
    state['sides']['opponent']['fort'] = 2
    match.state, match.ai_plan = state, {}
    match.draft_plan = {'orders': {str(gary.id): 'attack'}}
    match.deadline = timezone.now() - timedelta(seconds=1)
    match.save()

    with patch('thenewboston.hearthfront.services.engine.resolve_round', wraps=engine.resolve_round) as resolve:
        outcomes = race(
            [
                lambda: services.get_match(player, started['id']),
                lambda: services.get_match(player, started['id']),
            ]
        )
    assert outcomes == ['success', 'success']
    assert resolve.call_count == 1
    assert PlayerCrest.objects.filter(player=player, edition_id='oddwick').count() == 1
    assert ChapterProgress.objects.get(player=player, edition_id='oddwick').completed_stages == 5
    assert Card.objects.filter(owner=player).count() == 24
    assert services.me(player)['account']['balance'] == 10
    assert list(WalletEvent.objects.filter(player=player, kind='battle_reward').values_list('amount', 'reference')) == [
        (10, str(match.id))
    ]
    match.refresh_from_db()
    assert match.state['winner'] == 'player'
    assert match.state['finish_reason'] == 'fort_destroyed'
    assert match.state['_coin_reward'] == {'amount': 10}
