"""Exercise real inventory, battle resolution, and trading in one lifecycle."""

import random
from unittest.mock import patch

import pytest

from thenewboston.hearthfront import catalog, engine, services
from thenewboston.hearthfront.models import Card, Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


class OrderedRandom(random.Random):
    def shuffle(self, values):
        # Preserve the chosen opening hands; combat and persistence remain real.
        pass


@pytest.mark.parametrize('ending', ['concede', 'victory'])
def test_pack_cards_resolve_persist_and_keep_their_record_when_sold(ending):
    player = create_player(f'campaign-{ending}', 'Castle!Campaign!940')
    buyer = create_player(f'collector-{ending}', 'Castle!Collector!841')
    services.grant_coins(player.user.username, 100, reason='Purchase battle test pack')
    pack_ids = ['gary-the-gnome', 'steve-the-goose', 'healing-potion', 'ward', 'rage-brew']
    with patch('thenewboston.hearthfront.services.secrets.SystemRandom') as random_source:
        random_source.return_value.choices.return_value = [catalog.CARD_DEFINITIONS[value] for value in pack_ids]
        pack = services.buy_pack(player)
    purchased = {card['definition_id']: card['id'] for card in pack['cards']}
    gary, steve = purchased['gary-the-gnome'], purchased['steve-the-goose']
    potion, ward, rage = purchased['healing-potion'], purchased['ward'], purchased['rage-brew']

    # Replacing one starter copy of each purchased character preserves max-two.
    starters = list(player.cards.filter(starter=True).order_by('definition_id', 'id'))
    used_definitions = set()
    remaining = []
    for card in starters:
        if card.definition_id in ('gary-the-gnome', 'steve-the-goose') and card.definition_id not in used_definitions:
            used_definitions.add(card.definition_id)
            continue
        remaining.append(str(card.id))
    services.save_deck(player, [gary, steve, potion, ward, rage] + remaining[:19])

    opponents = [
        catalog.make_card(definition_id, card_id=f'enemy-{definition_id}-{copy}')
        for definition_id in catalog.STARTER_IDS
        for copy in range(2)
    ]
    enemy_gary, enemy_steve = opponents[0]['id'], opponents[2]['id']
    original_new_match = engine.new_match

    def ordered_match(cards):
        return original_new_match(cards, opponents, rng=OrderedRandom(9))

    def committed_opponent_plan(state, side):
        assert side == 'opponent'
        assert 'hand' not in state['sides']['player']
        if state['round'] == 2:
            return {'placements': [{'card_id': enemy_gary, 'lane': 0}], 'orders': {enemy_gary: 'attack'}}
        if state['round'] == 3:
            return {
                'placements': [{'card_id': enemy_steve, 'lane': 1}],
                'orders': {enemy_gary: 'attack', enemy_steve: 'attack'},
            }
        return {}

    with (
        patch('thenewboston.hearthfront.services.engine.new_match', side_effect=ordered_match),
        patch('thenewboston.hearthfront.services.engine.heuristic_plan', side_effect=committed_opponent_plan),
    ):
        state = services.start_match(player)
        match_id = state['id']

        def play(**plan):
            nonlocal state
            state = services.submit_plan(player, match_id, {'round': state['round'], **plan})

        play(placements=[{'card_id': gary, 'lane': 0}])
        play(placements=[{'card_id': steve, 'lane': 1}], orders={gary: 'attack'})
        assert Card.objects.get(pk=gary).health == 3
        assert state['sides']['player']['lanes'][0]['health'] == 1
        assert Card.objects.get(pk=gary).xp == 0

        # A potion saves Gary; both Steves die in the simultaneous exchange.
        play(items=[{'card_id': potion, 'target_id': gary}], orders={gary: 'attack', steve: 'attack'})
        assert Card.objects.get(pk=gary).health == 3
        assert state['sides']['player']['lanes'][0]['health'] == 1
        assert Card.objects.get(pk=steve).destroyed_at is None
        assert Card.objects.get(pk=potion).destroyed_at is not None
        assert Match.objects.get(pk=match_id).status == 'active'
        assert any(
            event['type'] == 'item' and event['card_id'] == potion and event['amount'] == 2 for event in state['log']
        )

        play(
            items=[{'card_id': ward, 'target_id': gary}, {'card_id': rage, 'target_id': gary}], orders={gary: 'attack'}
        )
        assert Card.objects.get(pk=ward).destroyed_at is not None
        assert Card.objects.get(pk=rage).destroyed_at is not None
        assert state['sides']['opponent']['fort'] == 21
        assert state['sides']['player']['lanes'][0]['attack'] == 2
        assert 'round_boost' not in state['sides']['player']['lanes'][0]

        if ending == 'concede':
            state = services.concede_match(player, match_id)
        else:
            while state['status'] == 'active':
                play(orders={gary: 'attack'})
                assert state['round'] <= 15
            assert state['winner'] == 'player'

    survivor = Card.objects.get(pk=gary)
    expected_xp = 2 if ending == 'victory' else 1
    expected_wins = int(ending == 'victory')
    assert (survivor.health, survivor.xp, survivor.matches, survivor.wins) == (3, expected_xp, 1, expected_wins)
    assert survivor.destroyed_at is None
    assert player.cards.filter(starter=True, xp__gt=0).count() == 0
    services.concede_match(player, match_id)
    services.get_match(player, match_id)
    survivor.refresh_from_db()
    assert (survivor.xp, survivor.matches, survivor.wins) == (expected_xp, 1, expected_wins)

    player.refresh_from_db()
    assert not set([potion, ward, rage]) & set(player.deck)
    assert steve in player.deck
    visible = {card['id'] for card in services.collection(player)}
    assert not set([potion, ward, rage]) & visible
    assert steve in visible
    assert gary in visible
    player.account.refresh_from_db()
    # Only a victory credits the configured reward; survival and concession do not.
    assert player.account.balance == (services.rules()['win_reward'] if ending == 'victory' else 0)

    listing = services.list_card(player, gary, 21)
    services.grant_coins(buyer.user.username, 21, reason='Purchase veteran character')
    purchase = services.buy_listing(buyer, listing['id'])
    assert purchase['fee'] == 2
    veteran = purchase['card']
    assert (veteran['health'], veteran['xp'], veteran['battles'], veteran['wins']) == (
        3,
        expected_xp,
        1,
        expected_wins,
    )
    survivor.refresh_from_db()
    assert survivor.owner == buyer
    player.account.refresh_from_db()
    assert player.account.balance == 19 + (services.rules()['win_reward'] if ending == 'victory' else 0)
