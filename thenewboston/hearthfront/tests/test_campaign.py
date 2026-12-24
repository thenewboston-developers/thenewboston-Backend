import json
import random
from collections import Counter

import pytest
from django.db import IntegrityError, transaction
from django.test import Client

from thenewboston.hearthfront import campaign, catalog, editions, engine, services
from thenewboston.hearthfront.models import Card, ChapterProgress, Listing, Match, PlayerCrest, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def player():
    return create_player('chapter-player', 'An!Unusual!Parade48')


@pytest.fixture
def client(player):
    client = Client()
    client.force_login(player.user)
    return client


def post(client, path, data=None):
    return client.post(f'/api/hearthfront/{path}', data=json.dumps(data or {}), content_type='application/json')


def finish(player, match_id, winner='player'):
    with transaction.atomic():
        match = services.locked_match(player, match_id)
        match.state = engine.concede(match.state, 'opponent' if winner == 'player' else 'player')
        services.apply_match_updates(match)
    return services.get_match(player, match_id)


def win_stage(player, edition_id, stage_number):
    match = services.start_match(player, edition_id, stage_number)
    return finish(player, match['id'])


def test_signup_receives_only_founding_crest_without_new_economy_rewards(player):
    assert list(player.crests.values_list('edition_id', flat=True)) == ['hearthlands']
    assert services.me(player)['unlocked_edition_ids'] == ['hearthlands']
    assert len(services.me(player)['crests']) == 1
    assert services.me(player)['crests'][0]['name'] == 'Old Boston Crest'
    assert player.cards.count() == 24
    assert player.account.balance == 0
    assert not WalletEvent.objects.filter(player=player).exists()


def test_repeated_site_bootstrap_preserves_founding_crest_and_existing_progress(player):
    first_card = player.cards.first()
    first_card.xp = 8
    first_card.save(update_fields=['xp'])
    services.grant_coins(player.user.username, 17)
    original_deck = player.deck.copy()
    assert services.ensure_player(player.user).pk == player.pk
    assert services.ensure_player(player.user).pk == player.pk
    player.refresh_from_db()
    first_card.refresh_from_db()
    assert list(player.crests.values_list('edition_id', flat=True)) == ['hearthlands']
    assert player.cards.count() == 24
    assert player.deck == original_deck
    assert first_card.xp == 8
    assert services.me(player)['account']['balance'] == 17


def test_player_created_during_rollout_receives_founding_access_only(player, client):
    player.crests.all().delete()
    services.grant_coins(player.user.username, 100)
    result = post(client, 'packs')
    assert result.status_code == 200
    assert {card['edition_id'] for card in result.json()['cards']} == {'hearthlands'}
    assert campaign.crest_ids(player) == {'hearthlands'}
    assert post(client, 'packs', {'edition_id': 'oddwick'}).status_code == 403


def test_public_profile_lists_earned_crests_and_real_chapter_opponents(player):
    result = win_stage(player, 'oddwick', 1)
    client = Client()
    profile = client.get(f'/api/hearthfront/profiles/{player.user.username}').json()
    assert [crest['edition_id'] for crest in profile['crests']] == ['hearthlands']
    history = client.get(f'/api/hearthfront/profiles/{player.user.username}/battles').json()['results']
    assert history[0]['id'] == result['id']
    assert history[0]['opponent'] == 'The Welcome Wagon'
    assert history[0]['chapter_id'] == 'oddwick' and history[0]['stage_number'] == 1


def test_catalog_and_edition_previews_are_public_and_filterable(player):
    client = Client()
    data = client.get('/api/hearthfront/catalog?edition_id=oddwick').json()
    assert len(data['cards']) == 32
    assert {card['edition_id'] for card in data['cards']} == {'oddwick'}
    assert [edition['id'] for edition in data['editions']] == list(editions.EDITIONS)
    assert data['editions'][0]['name'] == 'Old Boston'
    assert data['editions'][0]['crest_name'] == 'Old Boston Crest'
    assert all(not edition['can_buy_packs'] for edition in data['editions'])
    assert client.get('/api/hearthfront/catalog?edition_id=missing').status_code == 400
    assert client.get('/api/hearthfront/editions').status_code == 200
    assert client.get('/api/hearthfront/campaign').status_code == 401


def test_campaign_reports_sequential_stages_and_next_chapter_gate(client):
    chapters = client.get('/api/hearthfront/campaign').json()['chapters']
    assert len(chapters) == 3
    assert [chapter['unlocked'] for chapter in chapters] == [True, False, False]
    assert [stage['unlocked'] for stage in chapters[0]['stages']] == [True, False, False, False, False]
    assert all(len(chapter['stages']) == 5 for chapter in chapters)
    assert chapters[0]['stages'][-1]['is_boss']
    assert post(client, 'campaign/oddwick/stages/2/start').status_code == 403
    assert post(client, 'campaign/starfall/stages/1/start').status_code == 403
    assert post(client, 'campaign/hearthlands/stages/1/start').status_code == 400
    assert post(client, 'campaign/oddwick/stages/0/start').status_code == 400
    assert post(client, 'campaign/oddwick/stages/6/start').status_code == 400


@pytest.mark.parametrize('edition_id', ('oddwick', 'starfall', 'neon-nexus'))
def test_every_stage_uses_a_valid_deck_exclusively_from_its_edition(edition_id):
    for number in range(1, 6):
        cards = campaign.opponent_cards(edition_id, number, random.Random(number))
        assert len(cards) == 24
        assert {card['edition_id'] for card in cards} == {edition_id}
        assert set(Counter(card['definition_id'] for card in cards).values()) == {2}
        assert sum(card['type'] == 'item' for card in cards) == 6
        characters = [card for card in cards if card['type'] == 'character']
        assert {card['level'] for card in characters} == {editions.STAGE_LEVELS[number - 1]}
        assert Counter(card['rarity'] for card in characters) == {
            rarity: count * 2 for rarity, count in editions.STAGE_DECKS[number - 1].items() if count
        }
        engine.new_match(catalog.starter_cards(), cards, random.Random(number))


def test_first_victory_persists_and_loss_does_not_reset_or_advance(player, client):
    result = win_stage(player, 'oddwick', 1)
    assert result['campaign_progress'] == {'completed_stages': 1, 'next_stage': 2, 'completed': False}
    assert result['crest_earned'] is None
    second = services.start_match(player, 'oddwick', 2)
    assert second['chapter_id'] == 'oddwick' and second['stage_number'] == 2
    assert second['opponent_name'] == 'The Midnight Diner'
    active = client.get('/api/hearthfront/campaign').json()['active_match']
    assert active == {'id': second['id'], 'chapter_id': 'oddwick', 'stage_number': 2}
    finish(player, second['id'], 'opponent')
    assert campaign.progress_json(player, 'oddwick')['completed_stages'] == 1
    with pytest.raises(services.GameError, match='previous stage'):
        services.start_match(player, 'oddwick', 3)
    assert services.start_match(player, 'oddwick', 2)['status'] == 'active'


def test_five_wins_grant_one_crest_victory_coins_only_and_allow_next_chapter(player):
    initial_cards = set(player.cards.values_list('id', flat=True))
    reward = services.rules()['win_reward']
    services.grant_coins(player.user.username, 300, reason='Campaign balance check')
    for stage in range(1, 6):
        result = win_stage(player, 'oddwick', stage)
        assert result['campaign_progress']['completed_stages'] == stage
        assert result['coin_reward'] == {'amount': reward}
        assert result['stage_cleared'] == {
            'edition_id': 'oddwick',
            'stage_number': stage,
            'first_clear': True,
            'boss': stage == 5,
        }
        if stage < 5:
            assert result['next_stage']['edition_id'] == 'oddwick'
            assert result['next_stage']['stage_number'] == stage + 1
            assert result['next_stage']['new_chapter'] is False
    assert result['crest_earned'] == {'edition_id': 'oddwick', 'name': 'Oddwick Crest'}
    assert result['campaign_progress'] == {'completed_stages': 5, 'next_stage': None, 'completed': True}
    assert result['next_stage'] == {
        'edition_id': 'starfall',
        'chapter_name': 'Visitors from Starfall',
        'stage_number': 1,
        'stage_name': 'First Contact',
        'opponent_name': 'The Landing Party',
        'is_boss': False,
        'new_chapter': True,
    }
    assert [stage['completed'] for stage in result['chapter_path']] == [True] * 5
    assert player.crests.filter(edition_id='oddwick').count() == 1
    # Victories credit coins but never cards or packs.
    assert set(player.cards.values_list('id', flat=True)) == initial_cards
    assert services.me(player)['account']['balance'] == 300 + 5 * reward
    assert list(player.wallet_events.values_list('kind', flat=True)) == ['battle_reward'] * 5 + ['admin_grant']
    assert campaign.campaign_json(player)['chapters'][1]['unlocked']
    replay = win_stage(player, 'oddwick', 5)
    assert replay['crest_earned'] is None
    assert replay['stage_cleared']['first_clear'] is False
    assert player.crests.filter(edition_id='oddwick').count() == 1
    assert services.start_match(player, 'starfall', 1)['status'] == 'active'


def test_skirmish_victories_do_not_unlock_chapters(player):
    match = services.start_match(player)
    assert match['chapter_id'] is None and match['stage_number'] is None
    finish(player, match['id'])
    assert not ChapterProgress.objects.filter(player=player).exists()
    assert campaign.crest_ids(player) == {'hearthlands'}


def test_locked_packs_fail_before_charging_and_unlocked_pack_pool_is_scoped(player, client):
    services.grant_coins(player.user.username, 300, reason='Pack eligibility test')
    response = post(client, 'packs', {'edition_id': 'oddwick'})
    assert response.status_code == 403
    assert 'Oddwick Crest' in response.json()['error']
    assert services.me(player)['account']['balance'] == 300
    assert not player.wallet_events.filter(kind='pack').exists()
    assert post(client, 'packs', {'edition_id': ['oddwick']}).status_code == 400
    PlayerCrest.objects.create(player=player, edition_id='oddwick')
    result = post(client, 'packs', {'edition_id': 'oddwick'}).json()
    assert result['spent'] == 100 and len(result['cards']) == 5
    assert {card['edition_id'] for card in result['cards']} == {'oddwick'}
    result = post(client, 'packs').json()
    assert {card['edition_id'] for card in result['cards']} == {'hearthlands'}


def test_marketplace_explains_locked_ownership_and_never_transfers_or_spends(player, client):
    seller = create_player('parade-seller', 'An!Unusual!Parade49')
    PlayerCrest.objects.create(player=seller, edition_id='oddwick')
    definition_id = catalog.edition_character_ids('oddwick')[0]
    card = Card.objects.create(owner=seller, definition_id=definition_id, health=3)
    listing = services.list_card(seller, card.id, 50)
    services.grant_coins(player.user.username, 100)
    data = client.get('/api/hearthfront/listings').json()['listings'][0]
    assert not data['can_buy'] and data['required_crest_id'] == 'oddwick'
    assert 'Complete all five stages' in data['lock_reason']
    assert 'Oddwick Crest' in data['required_crest_name']
    response = post(client, f'listings/{listing["id"]}/buy')
    assert response.status_code == 403
    card.refresh_from_db()
    assert card.owner == seller
    assert Listing.objects.get(pk=listing['id']).status == 'active'
    assert services.me(player)['account']['balance'] == 100
    PlayerCrest.objects.create(player=player, edition_id='oddwick')
    assert client.get('/api/hearthfront/listings').json()['listings'][0]['can_buy']
    assert post(client, f'listings/{listing["id"]}/buy').status_code == 200
    card.refresh_from_db()
    assert card.owner == player


def test_deck_and_listing_services_enforce_crest_even_for_out_of_band_cards(player):
    definition_id = catalog.edition_character_ids('oddwick')[0]
    card = Card.objects.create(owner=player, definition_id=definition_id, health=3)
    with pytest.raises(services.GameError, match='Oddwick Crest'):
        services.save_deck(player, [*player.deck[:-1], str(card.id)])
    with pytest.raises(services.GameError, match='Oddwick Crest'):
        services.list_card(player, card.id, 50)
    PlayerCrest.objects.create(player=player, edition_id='oddwick')
    services.save_deck(player, [*player.deck[:-1], str(card.id)])


def test_live_match_never_exposes_balance_snapshot_or_other_private_metadata(player):
    result = services.start_match(player, 'oddwick', 1)
    match = Match.objects.get(pk=result['id'])
    assert len(match.state['_balance_snapshot']['sides']['opponent']['cards']) == 24
    match.state['_future_private_value'] = {'secret': 'hidden future data'}
    for side in ('player', 'opponent'):
        public = engine.public_state(match.state, side)
        assert not any(key.startswith('_') for key in public)
        assert 'deck' not in public['sides'][side]
        enemy = 'opponent' if side == 'player' else 'player'
        assert 'hand' not in public['sides'][enemy]
    assert '_balance_snapshot' not in json.dumps(result)


def test_database_constraints_reject_invalid_progress_and_partial_match_chapter(player):
    with pytest.raises(IntegrityError), transaction.atomic():
        ChapterProgress.objects.create(player=player, edition_id='oddwick', completed_stages=6)
    with pytest.raises(IntegrityError), transaction.atomic():
        PlayerCrest.objects.create(player=player, edition_id='hearthlands')
    result = services.start_match(player)
    with pytest.raises(IntegrityError), transaction.atomic():
        Match.objects.filter(pk=result['id']).update(chapter_id='oddwick')
