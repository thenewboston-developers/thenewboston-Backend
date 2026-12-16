"""Research uses real tournament transactions and persists country-wide knowledge."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError as ModelValidationError
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import research, services, world
from thenewboston.tribes.balance import resolve_balance
from thenewboston.tribes.models import Activity, PlotState
from thenewboston.tribes.rules import LEGACY_RECIPES, RECIPES

from .test_country_economy import act, add_citizen, fresh, land, seed_goods
from .test_places import own


@pytest.fixture
def research_game(country_game):
    game = country_game
    tournament = fresh(game)
    for tribe in tournament.state['tribes']:
        tribe['known_recipes'] = []
        tribe['leader_id'] = tribe['members'][0]['id']
    tournament.state['research_version'] = 1
    tournament.save(update_fields=['state'])
    return game


def place(game, item, level=1):
    tournament = fresh(game)
    plot = land(game)
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    entity = services._entity(tournament.state, item, 8, 8, status='ready')
    entity['level'] = level
    row.buildings.append(entity)
    row.save()
    tournament.save(update_fields=['state'])
    return plot['id'], entity['id']


def test_new_countries_know_start_recipes_and_require_school_and_ingredients(research_game):
    game = research_game
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert {'rope', 'log_ram', 'school', 'workshop'} <= set(own(state)['known_recipes'])
        assert 'catapult' not in own(state)['known_recipes']
        requirements = own(state)['research']['requirements']
        assert requirements['bronze'] == {'level': 1, 'ingredients_known': True, 'missing_prerequisites': []}
        assert requirements['brick_wall'] == {
            'level': 2,
            'ingredients_known': False,
            'missing_prerequisites': ['brick'],
        }
        with pytest.raises(ValidationError, match='Research catapult'):
            act(game, 'queue_job', kind='build', item='catapult', plot_id=land(game)['id'], tile_x=8, tile_y=8)
        with pytest.raises(ValidationError, match='School 1'):
            act(game, 'queue_job', kind='research', item='bronze')
        place(game, 'school', level=3)
        with pytest.raises(ValidationError, match='ingredients first.*bronze'):
            act(game, 'queue_job', kind='research', item='cannon_barrel')
        with pytest.raises(ValidationError, match='University 1'):
            act(game, 'queue_job', kind='research', item='steel')


def test_research_reserves_one_prototype_completes_once_for_the_country_and_is_public(research_game):
    game = research_game
    scientist = add_citizen(game, 'scientist')
    place(game, 'school')
    seed_goods(game, inventory={'copper': 9, 'tin': 3})
    with freeze_time(game['start']):
        request_id = uuid4()
        state = act(game, 'queue_job', user=scientist, request_id=request_id, kind='research', item='bronze')
        job = state['jobs'][-1]
        retry = act(game, 'queue_job', user=scientist, request_id=request_id, kind='research', item='bronze')
        assert retry['jobs'][-1]['id'] == job['id']
        assert own(retry)['inventory']['copper'] == 6
        assert job['kind'] == 'research' and job['quantity'] == 1
        assert own(state)['inventory']['copper'] == 6
        assert own(state)['inventory']['tin'] == 2
        assert own(state)['research']['job']['id'] == job['id']
        assert parse_datetime(job['end_at']) - parse_datetime(job['start_at']) == timedelta(hours=1)
        with pytest.raises(ValidationError, match='one recipe at a time'):
            act(game, 'queue_job', kind='research', item='brick')
        with pytest.raises(ValidationError, match='Only construction'):
            act(game, 'speed_up', job_id=job['id'])
    with freeze_time(game['start'] + timedelta(hours=1)):
        services.sweep_tournaments()
        services.sweep_tournaments()
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert 'bronze' in own(state)['known_recipes']
        assert own(state)['research']['job'] is None
        assert own(state)['inventory'].get('bronze', 0) == 0  # The prototype teaches a recipe, not extra goods.
        with pytest.raises(ValidationError, match='already knows'):
            act(game, 'queue_job', kind='research', item='bronze')
        public = services.get_state(game['bob'], game['tournament'].pk)
        assert 'bronze' in own(public)['known_recipes']
        assert sum('can now make bronze' in row['text'] for row in public['activity']) == 1
    assert Activity.objects.filter(tournament=game['tournament'], text__contains='can now make bronze').count() == 2


def test_cancelled_research_returns_materials_and_leaves_school_standing(research_game):
    game = research_game
    plot_id, school_id = place(game, 'school')
    seed_goods(game, inventory={'copper': 3, 'tin': 1})
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='research', item='bronze')
        state = act(game, 'cancel_job', job_id=state['jobs'][-1]['id'])
        assert own(state)['inventory']['copper'] == 3
        assert own(state)['research']['school']['id'] == school_id
        assert 'bronze' not in own(state)['known_recipes']
        with pytest.raises(ValidationError, match='cannot be demolished'):
            act(game, 'demolish_building', plot_id=plot_id, building_id=school_id)
        with pytest.raises(ValidationError, match='already has a school'):
            act(game, 'queue_job', kind='build', item='school', plot_id=plot_id, tile_x=0, tile_y=0)


def test_state_uses_the_same_tournament_costs_for_the_catalog_plots_and_school(research_game):
    game = research_game
    place(game, 'school')
    tournament = fresh(game)
    tournament.balance_settings = {
        'land_costs': {'tnb': 75, 'lumber': 3},
        'settlement_seconds': 90,
        'school_costs': {'2': {'lumber': 7}},
    }
    tournament.save(update_fields=['balance_settings'])
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], tournament.pk)
    balance = state['catalog']['balance']
    assert balance == resolve_balance(tournament.balance_settings)
    assert own(state)['research']['next_upgrade']['inputs'] == balance['school_costs']['2']
    assert state['plots']
    for plot in state['plots']:
        assert plot['price'] == 75
        assert plot['claim_costs'] == {'lumber': 3, 'stone': 20, 'bread': 10}
        assert plot['settlement_seconds'] == 90


def test_school_uses_configured_costs_and_all_six_levels(research_game):
    game = research_game
    plot_id, school_id = place(game, 'school')
    tournament = fresh(game)
    tournament.state['tribes'][0]['known_recipes'] = list(RECIPES)
    tournament.balance_settings = {'school_costs': {'2': {'lumber': 7}}, 'research_seconds': [17, 23, 29, 31, 37, 41]}
    tournament.save(update_fields=['state', 'balance_settings'])
    seed_goods(
        game,
        inventory={
            item: 1000
            for item in ('lumber', 'stone_block', 'brick', 'bronze', 'iron_ingot', 'steel', 'concrete', 'electronics')
        },
    )
    with freeze_time(game['start']):
        for target in range(2, 7):
            state = act(game, 'queue_job', kind='upgrade', plot_id=plot_id, building_id=school_id)
            job = state['jobs'][-1]
            if target == 2:
                assert own(state)['inventory']['lumber'] == 993
            state = act(game, 'speed_up', job_id=job['id'])
            assert own(state)['research']['school']['level'] == target
        assert own(state)['research']['next_upgrade'] is None
        with pytest.raises(ValidationError, match='maximum level'):
            act(game, 'queue_job', kind='upgrade', plot_id=plot_id, building_id=school_id)


def test_research_uses_tournament_duration_and_rejects_end_deadline(research_game):
    game = research_game
    place(game, 'school')
    tournament = fresh(game)
    tournament.balance_settings = {'research_seconds': [17, 23, 29, 31, 37, 41]}
    tournament.save(update_fields=['balance_settings'])
    seed_goods(game, inventory={'copper': 3, 'tin': 1})
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='research', item='bronze')
        job = state['jobs'][-1]
        assert parse_datetime(job['end_at']) - parse_datetime(job['start_at']) == timedelta(seconds=17)
        act(game, 'cancel_job', job_id=job['id'])
    with (
        freeze_time(tournament.ends_at - timedelta(seconds=16)),
        pytest.raises(ValidationError, match='before the tournament ends'),
    ):
        act(game, 'queue_job', kind='research', item='bronze')


def test_factory_conversion_preserves_workshop_recipes_and_sulfur_spans_fuel_batches(research_game):
    game = research_game
    plot_id, workshop_id = place(game, 'workshop', level=5)
    place(game, 'refinery')
    tournament = fresh(game)
    tournament.state['tribes'][0]['known_recipes'] = list(RECIPES)
    tournament.save(update_fields=['state'])
    seed_goods(game, inventory={'timber': 100, 'stone': 100, 'oil': 20, 'iron_ingot': 20, 'lumber': 20})
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='upgrade', item='factory', plot_id=plot_id, building_id=workshop_id)
        state = act(game, 'speed_up', job_id=state['jobs'][-1]['id'])
        assert own(state)['sites']['factory']['id'] == workshop_id
        assert own(state)['sites']['workshop']['id'] == workshop_id
        with pytest.raises(ValidationError, match='includes.*workshop'):
            act(game, 'queue_job', kind='build', item='workshop', plot_id=plot_id, tile_x=0, tile_y=0)
        act(game, 'queue_job', kind='craft', item='axe')
        for quantity in (2, 3, 5):
            state = act(game, 'queue_job', kind='craft', item='fuel', quantity=quantity)
        end = parse_datetime(state['jobs'][-1]['end_at'])
    with freeze_time(end):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['inventory']['fuel'] == 10
        assert own(state)['inventory']['sulfur'] == 2
        assert own(state)['inventory']['axe'] == 1


def test_legacy_tournaments_keep_preexisting_recipes(research_game):
    game = research_game
    tournament = fresh(game)
    del tournament.state['research_version']
    tournament.save(update_fields=['state'])
    with freeze_time(game['start']):
        state = services.get_state(game['alice'], tournament.pk)
    assert set(LEGACY_RECIPES) <= set(own(state)['known_recipes'])
    assert 'cannon' not in own(state)['known_recipes']


def test_school_construction_uses_tournament_cost_and_finishes_through_worker(research_game):
    game = research_game
    tournament = fresh(game)
    tournament.balance_settings = {'school_costs': {'1': {'timber': 7, 'stone': 9}}}
    tournament.save(update_fields=['balance_settings'])
    seed_goods(game, inventory={'timber': 7, 'stone': 9})
    tournament = fresh(game)
    chosen = None
    for plot in tournament.state['plots']:
        if plot['tribe_id'] != 1 or plot['terrain'] == 'sea':
            continue
        row = services._plot_row(tournament, plot['id'])
        for y in range(14):
            for x in range(14):
                try:
                    world.validate_placement(tournament, plot, 'school', x, y, row)
                except ValidationError:
                    continue
                chosen = (plot['id'], x, y)
                break
            if chosen:
                break
        if chosen:
            break
    assert chosen is not None
    plot_id, x, y = chosen
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='build', item='school', plot_id=plot_id, tile_x=x, tile_y=y)
        assert own(state)['inventory']['timber'] == own(state)['inventory']['stone'] == 0
        assert own(state)['research']['school']['status'] == 'constructing'
        assert own(state)['research']['available'] == []
        assert own(state)['research']['next_upgrade'] is None
        job = state['jobs'][-1]
    with freeze_time(parse_datetime(job['end_at'])):
        services.sweep_tournaments()
        state = services.get_state(game['alice'], tournament.pk)
        assert own(state)['research']['school']['level'] == 1


def test_nuclear_construction_is_public_without_revealing_reserved_inventory(research_game):
    game = research_game
    place(game, 'missile_works')
    tournament = fresh(game)
    tournament.state['tribes'][0]['known_recipes'] = list(RECIPES)
    tournament.save(update_fields=['state'])
    seed_goods(game, inventory=RECIPES['nuclear_warhead']['inputs'])
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='craft', item='nuclear_warhead')
        public = services.get_state(game['bob'], tournament.pk)
        assert public['nuclear_projects'] == [
            {
                key: state['jobs'][-1][key]
                for key in ('id', 'tribe_id', 'item', 'plot_id', 'start_at', 'end_at', 'status')
            }
        ]
        assert own(public)['inventory'] is None
        assert public['jobs'] == []


def test_all_six_eras_can_be_researched_and_school_upgrades_do_not_deadlock(research_game):
    """Walk the actual jobs/worker path, funding prototypes as if materials had arrived through trade."""
    game = research_game
    plot_id, school_id = place(game, 'school')
    tournament = fresh(game)
    tournament.balance_settings = {'research_seconds': [1] * 6}
    tournament.save(update_fields=['balance_settings'])
    now = game['start']
    for level in range(1, 7):
        tribe = tournament.state['tribes'][0]
        while True:
            known = research.known_recipes(tribe)
            remaining = {item for item, recipe in RECIPES.items() if recipe['research_level'] <= level} - known
            if not remaining:
                break
            ready = sorted(
                item for item in remaining if not research.missing_prerequisites(known, RECIPES[item]['inputs'])
            )
            assert ready, f'No research path through {research.level_name(level)}: {remaining}'
            item = ready[0]
            tribe['inventory'].update(RECIPES[item]['inputs'])
            services._queue(tournament, tribe, game['alice'], {'kind': 'research', 'item': item}, now)
            now += timedelta(seconds=1)
            services._advance(tournament, now)
            assert item in research.known_recipes(tribe)
        if level < 6:
            upgrade = research.school_upgrade(resolve_balance(), level)
            tribe['inventory'].update(upgrade['inputs'])
            services._queue(
                tournament,
                tribe,
                game['alice'],
                {
                    'kind': 'upgrade',
                    'plot_id': plot_id,
                    'building_id': school_id,
                },
                now,
            )
            now = parse_datetime(tournament.state['jobs'][-1]['end_at'])
            services._advance(tournament, now)
    assert set(RECIPES) == research.known_recipes(tribe)
    assert {'nuclear_missile', 'atomic_bomber', 'fallout_shelter'} <= research.known_recipes(tribe)
    tournament.refresh_from_db()
    assert set(RECIPES) == research.known_recipes(tournament.state['tribes'][0])


@pytest.mark.parametrize(
    'settings',
    [
        {'research_seconds': [1]},
        {'research_seconds': [True] * 6},
        {'school_costs': {'7': {'timber': 1}}},
        {'school_costs': {'2': {'uranium_ore': 1}}},
        {'school_costs': {'1': {'timber': 0}}},
    ],
)
def test_research_balance_rejects_invalid_overrides(settings):
    with pytest.raises(ModelValidationError):
        resolve_balance(settings)
