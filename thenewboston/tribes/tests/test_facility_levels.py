"""Each level of the furnace and of the workshop makes the work that needs it faster, as each level of a production
building makes more."""

from datetime import timedelta

from django.utils.dateparse import parse_datetime
from freezegun import freeze_time

from thenewboston.tribes import services
from thenewboston.tribes.rules import RECIPES, catalog, work_seconds

from .test_country_economy import act, add_citizen, fresh, land, seed_goods
from .test_places import build, facility, finish_now, own


def stored(game, job):
    return next(row for row in fresh(game).state['jobs'] if row['id'] == job['id'])


def length(job):
    return parse_datetime(job['end_at']) - parse_datetime(job['start_at'])


def upgrade(game, building_id):
    """Raise a building of the United States one level at once."""
    state = act(game, 'queue_job', kind='upgrade', plot_id=land(game)['id'], building_id=building_id)
    return finish_now(game, state)


def test_the_furnace_and_the_workshop_set_the_pace_of_the_work_that_needs_them(country_game):
    assert {'furnace', 'workshop', 'refinery', 'factory', 'missile_works'} <= set(catalog()['faster_by_level'])
    assert 'school' not in catalog()['faster_by_level']
    assert [work_seconds('iron_ingot', level) for level in range(1, 6)] == [180, 90, 60, 45, 36]
    assert [work_seconds('axe', level) for level in range(1, 6)] == [1800, 900, 600, 450, 360]
    assert work_seconds('bombard', 5) == 4320
    assert work_seconds('fortress', 2) == RECIPES['fortress']['seconds'] / 2
    # Work that needs neither building has nothing to speed it up
    for item in ('bread', 'scorpion', 'barricade', 'farm'):
        assert work_seconds(item, 5) == RECIPES[item]['seconds']


def test_work_queued_after_an_upgrade_smelts_faster_and_earlier_work_keeps_its_pace(country_game):
    game = country_game
    smith = add_citizen(game, 'smith')
    furnace = facility(game, 'furnace')
    seed_goods(game, inventory={'iron_ore': 40, 'coal': 20, 'timber': 20, 'stone': 20, 'wheat': 4})
    with freeze_time(game['start']):
        slow = act(game, 'queue_job', user=smith, kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
        assert slow['seconds_each'] == 180
        assert length(slow) == timedelta(minutes=30)
        state = upgrade(game, furnace)
        assert own(state)['sites']['furnace']['level'] == 2
        fast = act(game, 'queue_job', kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
        assert fast['seconds_each'] == 90
        assert length(fast) == timedelta(minutes=15)
        # Hand work has no building to speed it up
        assert act(game, 'queue_job', kind='craft', item='bread')['jobs'][-1]['seconds_each'] == 180
    with freeze_time(game['start'] + timedelta(minutes=9)):
        services.get_state(game['alice'], game['tournament'].pk)
        assert stored(game, slow)['completed'] == 3
        assert stored(game, fast)['completed'] == 6
        assert fresh(game).state['tribes'][0]['inventory']['iron_ingot'] == 9


def test_a_higher_workshop_makes_tools_and_builds_its_weapons_faster(country_game):
    game = country_game
    workshop = facility(game, 'workshop')
    plot = land(game)
    seed_goods(game, inventory={'timber': 20, 'stone': 20, 'iron_ingot': 12, 'lumber': 22})
    with freeze_time(game['start']):
        upgrade(game, workshop)
        axe = act(game, 'queue_job', kind='craft', item='axe')['jobs'][-1]
        assert axe['seconds_each'] == 900
        assert length(axe) == timedelta(minutes=15)
        # A weapon that needs the workshop is built on its own tile, as fast as the workshop's level allows
        state, catapult = build(game, 'catapult', plot, 0, 0)
        assert length(catapult) == timedelta(hours=1)
        assert 'facility_id' not in catapult
    with freeze_time(game['start'] + timedelta(minutes=75)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert own(state)['inventory']['axe'] == 1
        [unit] = state['units']
        assert unit['item'] == 'catapult'


def test_crafting_queued_before_jobs_kept_a_pace_takes_the_recipe_time(country_game):
    game = country_game
    facility(game, 'furnace')
    seed_goods(game, inventory={'iron_ore': 20, 'coal': 10})
    with freeze_time(game['start']):
        job = act(game, 'queue_job', kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
    tournament = fresh(game)
    del next(row for row in tournament.state['jobs'] if row['id'] == job['id'])['seconds_each']
    tournament.save(update_fields=['state'])
    with freeze_time(game['start'] + timedelta(minutes=9)):
        services.get_state(game['alice'], game['tournament'].pk)
        assert stored(game, job)['completed'] == 3
