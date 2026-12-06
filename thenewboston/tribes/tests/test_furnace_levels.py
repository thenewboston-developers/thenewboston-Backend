"""Each level of a furnace smelts faster, as each level of a production building makes more."""

from datetime import timedelta

from django.utils.dateparse import parse_datetime
from freezegun import freeze_time

from thenewboston.tribes import services
from thenewboston.tribes.rules import RECIPES, catalog, craft_seconds

from .test_country_economy import act, add_citizen, fresh, land, seed_goods
from .test_places import facility, finish_now, own


def stored(game, job):
    return next(row for row in fresh(game).state['jobs'] if row['id'] == job['id'])


def test_only_the_furnace_sets_its_pace_by_level(country_game):
    assert catalog()['faster_by_level'] == ['furnace']
    assert [craft_seconds('iron_ingot', level) for level in range(1, 6)] == [180, 90, 60, 45, 36]
    assert craft_seconds('axe', 5) == RECIPES['axe']['seconds']
    assert craft_seconds('bread', 5) == RECIPES['bread']['seconds']


def test_work_queued_after_an_upgrade_smelts_faster_and_earlier_work_keeps_its_pace(country_game):
    game = country_game
    smith = add_citizen(game, 'smith')
    furnace = facility(game, 'furnace')
    seed_goods(game, inventory={'iron_ore': 40, 'coal': 20, 'timber': 20, 'stone': 20, 'wheat': 4})
    with freeze_time(game['start']):
        slow = act(game, 'queue_job', user=smith, kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
        assert slow['seconds_each'] == 180
        assert parse_datetime(slow['end_at']) - parse_datetime(slow['start_at']) == timedelta(minutes=30)
        state = act(game, 'queue_job', kind='upgrade', plot_id=land(game)['id'], building_id=furnace)
        state = finish_now(game, state)
        assert own(state)['sites']['furnace']['level'] == 2
        fast = act(game, 'queue_job', kind='craft', item='iron_ingot', quantity=10)['jobs'][-1]
        assert fast['seconds_each'] == 90
        assert parse_datetime(fast['end_at']) - parse_datetime(fast['start_at']) == timedelta(minutes=15)
        # Hand work has no building to speed it up
        assert act(game, 'queue_job', kind='craft', item='bread')['jobs'][-1]['seconds_each'] == 180
    with freeze_time(game['start'] + timedelta(minutes=9)):
        services.get_state(game['alice'], game['tournament'].pk)
        assert stored(game, slow)['completed'] == 3
        assert stored(game, fast)['completed'] == 6
        assert fresh(game).state['tribes'][0]['inventory']['iron_ingot'] == 9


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
