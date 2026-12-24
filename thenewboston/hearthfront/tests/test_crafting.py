"""Elapsed crafting time follows prior eligibility, never current-state backdating."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from thenewboston.hearthfront import alliances, catalog, crafting, engine, services
from thenewboston.hearthfront.alliance_models import Alliance, CraftInventory, CraftProject
from thenewboston.hearthfront.models import WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def player():
    result = create_player('Artisan', 'Herbs!And!Forts!2174')
    services.grant_coins(result.user.username, 5000)
    return result


@pytest.fixture
def forge(player):
    team = Alliance.objects.get(pk=alliances.create(player, 'Busy smiths')['alliance']['id'])
    team.bank_coins = 3000
    team.materials = {'herbs': 100, 'ore': 100, 'essence': 100}
    team.save()
    alliances.set_stance(player, team.pk, 'ready')
    team.refresh_from_db()
    return team


def start(player, forge, recipe='rage-brew'):
    response = crafting.start_project(player, recipe, str(uuid4()), forge.pk)
    return CraftProject.objects.get(pk=response['project']['id'])


def at(when):
    return patch('django.utils.timezone.now', return_value=when)


def test_personal_supplies_and_project_retry_issue_exactly_one_collectible(player):
    key = str(uuid4())
    crafting.buy_supplies(player, 'herbs', 2, key)
    assert crafting.buy_supplies(player, 'herbs', 2, key)['replayed']
    assert services.me(player)['account']['balance'] == 4994
    key = str(uuid4())
    result = crafting.start_project(player, 'healing-potion', key)
    assert crafting.start_project(player, 'healing-potion', key)['replayed']
    project = CraftProject.objects.get(pk=result['project']['id'])
    assert CraftInventory.objects.get(player=player).materials == {}
    with at(project.created_at + timedelta(seconds=61)):
        crafting.overview(player)
        crafting.overview(player)
    project.refresh_from_db()
    assert project.status == 'completed'
    assert player.cards.filter(definition_id='healing-potion', destroyed_at__isnull=True).count() == 1
    assert WalletEvent.objects.filter(kind='craft_supplies').count() == 1


def test_personal_material_failure_preserves_funds_and_prevents_duplicate_projects(player):
    with pytest.raises(services.GameError):
        crafting.start_project(player, 'healing-potion', str(uuid4()))
    assert not CraftProject.objects.exists()
    crafting.buy_supplies(player, 'herbs', 4, str(uuid4()))
    crafting.start_project(player, 'healing-potion', str(uuid4()))
    with pytest.raises(services.GameError, match='current'):
        crafting.start_project(player, 'healing-potion', str(uuid4()))
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 2}


@pytest.mark.parametrize('material, amount', [('herbs', True), ('herbs', 101), ([], 1), ({}, 1), ('unknown', 1)])
def test_invalid_supply_quantities_do_not_spend(player, material, amount):
    with pytest.raises(services.GameError):
        crafting.buy_supplies(player, material, amount, str(uuid4()))
    assert services.me(player)['account']['balance'] == 5000


def test_bank_threshold_drop_pauses_elapsed_then_resumes_without_backdating(player, forge):
    project = start(player, forge, 'ward')
    first = project.created_at
    with at(first + timedelta(seconds=100)):
        alliances.bank(player, forge.pk, direction='withdraw', kind='coins', amount=2200, request_id=str(uuid4()))
    project.refresh_from_db()
    assert project.progress_seconds == pytest.approx(100)
    with at(first + timedelta(seconds=400)):
        alliances.bank(player, forge.pk, direction='deposit', kind='coins', amount=200, request_id=str(uuid4()))
    project.refresh_from_db()
    assert project.progress_seconds == pytest.approx(100)
    with at(first + timedelta(seconds=500)):
        alliances.detail(player, forge.pk)
    project.refresh_from_db()
    assert project.progress_seconds == pytest.approx(200)


def test_ready_exit_counts_only_until_exact_peace_boundary(player, forge, settings):
    settings.BATTLE_ALLIANCE_READY_EXIT_SECONDS = 60
    project = start(player, forge)
    first = project.created_at
    with at(first + timedelta(seconds=20)):
        alliances.set_stance(player, forge.pk, 'peaceful')
    with at(first + timedelta(seconds=200)):
        alliances.detail(player, forge.pk)
    forge.refresh_from_db()
    project.refresh_from_db()
    assert forge.state == 'peaceful'
    assert project.progress_seconds == pytest.approx(80)
    with at(first + timedelta(seconds=250)):
        alliances.set_stance(player, forge.pk, 'ready')
    with at(first + timedelta(seconds=300)):
        alliances.detail(player, forge.pk)
    project.refresh_from_db()
    assert project.progress_seconds == pytest.approx(130)


def test_war_pause_and_capture_preserve_remaining_work_and_new_owner(player, forge):
    project = start(player, forge)
    first = project.created_at
    with at(first + timedelta(seconds=100)):
        alliances.advance_alliance(forge)
        forge.state = 'war'
        forge.save()
    with at(first + timedelta(seconds=500)):
        alliances.advance_alliance(forge)
    project.refresh_from_db()
    assert project.progress_seconds == pytest.approx(100)
    winner = Alliance.objects.create(name='Victors', name_key='victors', state='peaceful', bank_coins=1000)
    project.alliance = winner
    project.updated_at = first + timedelta(seconds=500)
    project.save()
    winner.state = 'ready'
    winner.save()
    with at(first + timedelta(seconds=701)):
        alliances.advance_alliance(winner)
        alliances.advance_alliance(winner)
    winner.refresh_from_db()
    forge.refresh_from_db()
    assert winner.items == {'rage-brew': 1}
    assert forge.items == {}


def test_slot_loss_pauses_later_project_and_freed_slot_progresses_exactly(player, forge, settings):
    settings.BATTLE_CRAFT_RAGE_SECONDS = 100
    moment = timezone.now()
    with at(moment):
        first = start(player, forge)
        second = start(player, forge)
    with at(moment + timedelta(seconds=10)):
        alliances.bank(player, forge.pk, direction='withdraw', kind='coins', amount=2800, request_id=str(uuid4()))
    with at(moment + timedelta(seconds=150)):
        alliances.detail(player, forge.pk)
    first.refresh_from_db()
    second.refresh_from_db()
    completed, running = sorted([first, second], key=lambda p: p.status == 'active')
    assert completed.status == 'completed'
    assert running.progress_seconds == pytest.approx(60)  # ten shared + fifty in the freed slot
    forge.refresh_from_db()
    assert forge.items == {'rage-brew': 1}


def test_project_reserves_materials_no_cancel_and_respects_unlocked_slots(player, forge):
    projects = [start(player, forge) for _ in range(3)]
    with pytest.raises(services.GameError, match='slot'):
        start(player, forge)
    forge.refresh_from_db()
    assert forge.materials['herbs'] == 94
    assert forge.materials['essence'] == 97
    assert len(projects) == 3
    forge.state = 'war'
    forge.save()
    with pytest.raises(services.GameError, match='locked'):
        start(player, forge)


def test_craft_start_failure_rolls_back_reserved_materials(player, forge):
    before = dict(forge.materials)
    with patch('thenewboston.hearthfront.alliances.event', side_effect=services.GameError('Log failure')):
        with pytest.raises(services.GameError):
            start(player, forge)
    forge.refresh_from_db()
    assert forge.materials == before
    assert not CraftProject.objects.exists()


def test_worker_completion_is_idempotent(player, forge):
    project = start(player, forge)
    now = project.created_at + timedelta(seconds=301)
    crafting.tick_alliances(now)
    crafting.tick_alliances(now)
    forge.refresh_from_db()
    assert forge.items == {'rage-brew': 1}


def test_special_recipes_require_ready_and_funds_before_reserving_materials(player, forge):
    forge.state = 'peaceful'
    forge.save(update_fields=['state'])
    with pytest.raises(services.GameError, match='ready'):
        start(player, forge)
    assert not CraftProject.objects.exists()
    forge.state = 'ready'
    forge.bank_coins = 200
    forge.save(update_fields=['state', 'bank_coins'])
    with pytest.raises(services.GameError, match='unlocked'):
        start(player, forge, 'ward')
    forge.refresh_from_db()
    assert forge.materials == {'herbs': 100, 'ore': 100, 'essence': 100}


def test_completing_freed_slot_never_backdates_project_created_later(player, forge, settings):
    settings.BATTLE_CRAFT_RAGE_SECONDS = 100
    moment = timezone.now()
    with at(moment):
        first = start(player, forge)
    with at(moment + timedelta(seconds=50)):
        second = start(player, forge)
    with at(moment + timedelta(seconds=120)):
        alliances.detail(player, forge.pk)
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == 'completed'
    assert second.progress_seconds == pytest.approx(70)


@pytest.mark.parametrize('remaining', [1e-12, 1e-7, 0])
def test_fractional_completion_residue_cannot_stall_the_shared_clock(player, forge, remaining):
    project = start(player, forge)
    project.progress_seconds = project.duration_seconds - remaining
    project.save(update_fields=['progress_seconds'])
    finish = project.updated_at + timedelta(microseconds=1)
    # Bound iterations so a regression reports a failure rather than hanging the
    # entire suite while the global alliance lock is held.
    with patch('thenewboston.hearthfront.crafting.forge_slots', side_effect=[3] * 20):
        crafting.tick_alliances(finish)
        crafting.tick_alliances(finish)
    project.refresh_from_db()
    forge.refresh_from_db()
    assert project.status == 'completed'
    assert project.progress_seconds == project.duration_seconds
    assert project.completed_at == finish
    assert forge.items == {'rage-brew': 1}


def test_future_capture_checkpoint_never_backdates_or_stalls_a_project(player, forge):
    local = start(player, forge)
    old_owner = Alliance.objects.create(name='Captured smiths', name_key='captured smiths')
    checkpoint = local.updated_at + timedelta(seconds=10)
    captured = CraftProject.objects.create(
        alliance=old_owner,
        created_by=player,
        recipe_id='rage-brew',
        output_definition_id='rage-brew',
        ingredients={'herbs': 2, 'essence': 1},
        required_balance=200,
        duration_seconds=300,
        progress_seconds=300 - 1e-12,
        created_at=local.created_at - timedelta(days=1),
        updated_at=checkpoint,
    )
    captured.alliance = forge
    captured.save(update_fields=['alliance'])
    with patch('thenewboston.hearthfront.crafting.forge_slots', side_effect=[3] * 30):
        crafting.tick_alliances(checkpoint - timedelta(seconds=5))
        captured.refresh_from_db()
        assert captured.status == 'active'
        assert captured.updated_at == checkpoint
        crafting.tick_alliances(checkpoint + timedelta(microseconds=1))
    captured.refresh_from_db()
    local.refresh_from_db()
    forge.refresh_from_db()
    assert captured.status == 'completed'
    assert captured.completed_at == checkpoint + timedelta(microseconds=1)
    assert local.progress_seconds == pytest.approx(10.000001)
    assert forge.items == {'rage-brew': 1}


def test_recipe_output_metadata_uses_live_playable_card_definitions():
    from thenewboston.hearthfront import catalog

    visible = crafting.recipes_json('personal') + crafting.recipes_json('alliance')
    assert {recipe['output_definition_id'] for recipe in visible} == {
        'healing-potion',
        'field-bandage',
        'trail-rations',
        'whetstone',
        'bark-buckler',
        'mending-wrap',
        'rage-brew',
        'ward',
        'amber-edge',
        'moonwell-flask',
        'moonweave-mantle',
    }
    for recipe in visible:
        output = recipe['output']
        assert output['type'] == 'item'
        for field in ('name', 'description', 'item_type', 'amount', 'play_cost'):
            assert output[field] == catalog.CARD_DEFINITIONS[recipe['output_definition_id']][field]
    assert all('output' not in recipe for recipe in crafting.recipes().values())


def test_workshop_shows_six_personal_recipes_and_unlocks_at_each_alliance_tier_with_unchanged_drops(player):
    result = crafting.overview(player)
    assert result['alliance'] is None
    assert [recipe['id'] for recipe in result['recipes']] == [
        'healing-potion',
        'field-bandage',
        'trail-rations',
        'whetstone',
        'bark-buckler',
        'mending-wrap',
    ]
    assert [recipe['id'] for recipe in result['alliance_recipes']] == [
        'rage-brew',
        'ward',
        'amber-edge',
        'moonwell-flask',
        'moonweave-mantle',
    ]
    assert {recipe['required_balance'] for recipe in result['alliance_recipes']} == {200, 1000, 3000}
    assert {supply['id'] for supply in result['supplies']} == {
        'herbs',
        'ore',
        'essence',
        'linen',
        'resin',
        'moonstone',
    }
    assert result['drop_rules'] == {'chance': 0.5, 'quantity': 1, 'weights': {'herbs': 60, 'ore': 30, 'essence': 10}}
    assert 'available from the start' in result['recipes'][0]['unlock_description'].lower()
    for recipe in result['alliance_recipes']:
        assert f'{recipe["required_balance"]:,}' in recipe['unlock_description']
        assert 'Ready for war' in recipe['unlock_description']
    assert 'battles drop supplies, not recipes' in result['readiness_guide']


def test_workshop_reports_current_alliance_readiness_after_scheduled_peace(player, forge):
    forge.peace_at = timezone.now() - timedelta(seconds=1)
    forge.save(update_fields=['peace_at'])
    result = crafting.overview(player)
    assert result['alliance'] == {
        'id': str(forge.id),
        'name': forge.name,
        'state': 'peaceful',
        'bank_coins': forge.bank_coins,
        'materials': forge.materials,
        'forge_slots': 3,
        'projects': [],
    }


@pytest.mark.parametrize(
    'recipe_id, ingredients, seconds, effect, amount, energy',
    [
        ('field-bandage', {'herbs': 1}, 45, 'heal', 2, 1),
        ('trail-rations', {'herbs': 3}, 120, 'heal', 5, 2),
        ('whetstone', {'ore': 1}, 60, 'boost', 1, 1),
        ('bark-buckler', {'herbs': 1, 'ore': 1}, 90, 'shield', 2, 1),
        ('mending-wrap', {'herbs': 2, 'linen': 2}, 150, 'heal', 4, 1),
    ],
)
def test_new_personal_recipes_consume_once_and_create_one_playable_tradeable_item(
    player, recipe_id, ingredients, seconds, effect, amount, energy
):
    CraftInventory.objects.create(player=player, materials=ingredients)
    definition = catalog.CARD_DEFINITIONS[recipe_id]
    assert definition['craft_only'] and definition['edition_id'] == 'hearthlands'
    assert (definition['item_type'], definition['amount'], definition['play_cost']) == (effect, amount, energy)
    assert recipe_id not in catalog.pack_definition_ids('hearthlands')
    key = str(uuid4())
    result = crafting.start_project(player, recipe_id, key)
    assert crafting.start_project(player, recipe_id, key)['replayed']
    project = CraftProject.objects.get(pk=result['project']['id'])
    assert project.duration_seconds == seconds
    assert CraftInventory.objects.get(player=player).materials == {}
    with at(project.created_at + timedelta(seconds=seconds + 1)):
        crafting.overview(player)
        crafting.overview(player)
    item = player.cards.get(definition_id=recipe_id)
    assert item.starter is False
    selected = list(player.deck[:-1]) + [str(item.pk)]
    cards = services.validate_deck(player, selected)
    match = engine.new_match([services.card_json(card) for card in cards])
    assert match['status'] == 'active'
    listing = services.list_card(player, str(item.pk), 10)
    buyer = create_player('CraftBuyer', 'More!Useful!Gear!2418')
    services.grant_coins(buyer.user.username, 10)
    services.buy_listing(buyer, listing['id'])
    item.refresh_from_db()
    assert item.owner_id == buyer.pk


def test_workshop_forge_snapshot_allows_shared_crafting_without_alliance_directory(player, forge):
    with patch(
        'thenewboston.hearthfront.services.me',
        side_effect=AssertionError('Workshop must not load the full player profile'),
    ):
        before = crafting.overview(player)
    result = crafting.start_project(player, 'rage-brew', str(uuid4()), before['alliance']['id'])
    after = crafting.overview(player)
    assert before['alliance']['forge_slots'] == 3
    assert after['alliance']['materials'] == {'herbs': 98, 'ore': 100, 'essence': 99}
    assert after['alliance']['bank_coins'] == before['alliance']['bank_coins']
    assert after['alliance']['projects'][0]['id'] == result['project']['id']
    assert after['account'] == services.me(player)['account']


def test_recipe_scope_cannot_bypass_alliance_requirements(player, forge):
    CraftInventory.objects.create(player=player, materials={'herbs': 100, 'ore': 100, 'essence': 100})
    for recipe_id, alliance_id in [('rage-brew', None), ('ward', None), ('field-bandage', forge.pk)]:
        with pytest.raises(services.GameError, match='Choose a recipe for this workshop'):
            crafting.start_project(player, recipe_id, str(uuid4()), alliance_id)
    assert not CraftProject.objects.exists()
    assert CraftInventory.objects.get(player=player).materials == {'herbs': 100, 'ore': 100, 'essence': 100}


@pytest.mark.parametrize(
    'recipe_id, ingredients, threshold, seconds, effect, amount, energy',
    [
        ('amber-edge', {'resin': 2, 'ore': 1, 'essence': 1}, 200, 360, 'boost', 3, 2),
        ('moonwell-flask', {'herbs': 2, 'linen': 1, 'moonstone': 1}, 1000, 900, 'heal', 7, 2),
        ('moonweave-mantle', {'linen': 3, 'resin': 2, 'moonstone': 2}, 3000, 1500, 'shield', 6, 2),
    ],
)
def test_new_alliance_recipes_buy_deposit_unlock_craft_and_withdraw_exactly_once(
    player, forge, recipe_id, ingredients, threshold, seconds, effect, amount, energy
):
    forge.materials = {}
    forge.bank_coins = threshold - 1
    forge.save(update_fields=['materials', 'bank_coins'])
    for material_id, count in ingredients.items():
        crafting.buy_supplies(player, material_id, count, str(uuid4()))
        alliances.bank(
            player,
            forge.pk,
            direction='deposit',
            kind='material',
            amount=count,
            material_id=material_id,
            request_id=str(uuid4()),
        )
    cost = sum(crafting.supplies()[material_id]['price'] * count for material_id, count in ingredients.items())
    assert services.me(player)['account']['balance'] == 5000 - cost
    assert CraftInventory.objects.get(player=player).materials == {}
    with pytest.raises(services.GameError):
        start(player, forge, recipe_id)
    forge.refresh_from_db()
    assert forge.materials == ingredients
    assert not CraftProject.objects.exists()

    alliances.bank(player, forge.pk, direction='deposit', kind='coins', amount=1, request_id=str(uuid4()))
    key = str(uuid4())
    result = crafting.start_project(player, recipe_id, key, forge.pk)
    assert crafting.start_project(player, recipe_id, key, forge.pk)['replayed']
    project = CraftProject.objects.get(pk=result['project']['id'])
    forge.refresh_from_db()
    assert project.duration_seconds == seconds
    assert forge.materials == {} and forge.bank_coins == threshold
    assert services.me(player)['account']['balance'] == 5000 - cost - 1
    with at(project.created_at + timedelta(seconds=seconds + 1)):
        crafting.overview(player)
        crafting.overview(player)
    forge.refresh_from_db()
    assert forge.items == {recipe_id: 1}
    key = str(uuid4())
    withdrawal = dict(direction='withdraw', kind='item', definition_id=recipe_id, amount=1, request_id=key)
    alliances.bank(player, forge.pk, **withdrawal)
    assert alliances.bank(player, forge.pk, **withdrawal)['replayed']
    item = player.cards.get(definition_id=recipe_id)
    definition = catalog.CARD_DEFINITIONS[recipe_id]
    assert definition['craft_only'] and definition['edition_id'] == 'hearthlands'
    assert (definition['item_type'], definition['amount'], definition['play_cost']) == (effect, amount, energy)
    assert not item.starter
    assert recipe_id not in catalog.pack_definition_ids('hearthlands')
    assert recipe_id not in catalog.edition_item_ids('hearthlands', include_craft_only=False)
    cards = services.validate_deck(player, list(player.deck[:-1]) + [str(item.pk)])
    assert engine.new_match([services.card_json(card) for card in cards])['status'] == 'active'


def test_legacy_supply_price_overrides_keep_the_new_shop_supplies_available(settings):
    settings.BATTLE_CRAFT_SUPPLY_PRICES = {'herbs': 9, 'ore': 7, 'essence': 13}
    assert {key: value['price'] for key, value in crafting.supplies().items()} == {
        'herbs': 9,
        'ore': 7,
        'essence': 13,
        'linen': 4,
        'resin': 8,
        'moonstone': 15,
    }
