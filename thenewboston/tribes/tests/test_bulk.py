"""One action that builds, calls off, moves or demolishes several things on the map."""

from datetime import timedelta

import pytest
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.tribes import services, wording
from thenewboston.tribes.accounting import verify_accounting
from thenewboston.tribes.models import ActionReceipt, Activity, PlotState
from thenewboston.tribes.rules import BULK_LIMIT, TILE_SIZE, catalog

from .test_attack_lifecycle import attack_game, launch, place  # noqa: F401
from .test_country_economy import act, fresh, seed_goods
from .test_places import add_citizen
from .test_production_layout import stand


def spots(*corners):
    return [{'tile_x': x, 'tile_y': y} for x, y in corners]


def row(y, count, start=0):
    return spots(*[(x, y) for x in range(start, start + count)])


def stock(game):
    return fresh(game).state['tribes'][0]['inventory']


def standing_on(game, plot):
    """What is on a plot, by ID."""
    plot_row = PlotState.objects.filter(tournament=game['tournament'], plot_id=plot['id']).first()
    return {entity['id']: entity for entity in plot_row.buildings} if plot_row else {}


def corners(game, plot, ids):
    entities = standing_on(game, plot)
    return [(entities[entity_id]['x'], entities[entity_id]['y']) for entity_id in ids]


def log(game):
    return list(Activity.objects.filter(tournament=game['tournament']).order_by('pk').values_list('text', flat=True))


def wall(game, plot, count, *, user=None, **data):
    """Queue a row of barricades and answer their jobs, oldest first."""
    queued = {job['id'] for job in fresh(game).state['jobs']}
    tiles = row(0, count)
    state = act(game, 'queue_builds', user=user, item='barricade', plot_id=plot['id'], tiles=tiles, **data)
    return [job for job in state['jobs'] if job['id'] not in queued]


def empty_land(game):
    """A US land plot that nothing stands on."""
    taken = {r.plot_id for r in PlotState.objects.filter(tournament=game['tournament']) if r.buildings}
    plots = fresh(game).state['plots']
    return next(p for p in plots if p['tribe_id'] == 1 and p['terrain'] == 'land' and p['id'] not in taken)


# Building


def test_one_order_builds_the_same_thing_on_every_tile_in_the_order_they_are_given(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 22})
    plot = empty_land(game)
    before = len(log(game))
    with freeze_time(game['start']):
        jobs = wall(game, plot, 4, source='tribe')
        # Each is work of its own and takes its own materials, one after another in the player's queue
        assert [(job['kind'], job['item'], job['quantity']) for job in jobs] == [('build', 'barricade', 1)] * 4
        assert [job['status'] for job in jobs] == ['working', 'queued', 'queued', 'queued']
        starts = [(parse_datetime(job['start_at']) - game['start']).total_seconds() / 60 for job in jobs]
        assert starts == [0, 40, 80, 120]
        assert stock(game)['lumber'] == 2
        sites = standing_on(game, plot)
        assert [(sites[job['building_id']]['x'], sites[job['building_id']]['y']) for job in jobs] == [
            (0, 0),
            (1, 0),
            (2, 0),
            (3, 0),
        ]
        assert {site['status'] for site in sites.values()} == {'constructing'}
        # The order is one entry of the country's record
        assert log(game)[before:] == [f'queued 4 barricades on {wording.plot_name(plot)}.']
        # One of them is finished early and another called off without touching the rest
        act(game, 'cancel_job', job_id=jobs[3]['id'])
        assert stock(game)['lumber'] == 7
    with freeze_time(game['start'] + timedelta(minutes=80)):
        assert [
            site['status'] for site in services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings']
        ] == [
            'ready',
            'ready',
            'constructing',
        ]
    verify_accounting(fresh(game))


def test_a_bulk_order_from_the_pack_takes_its_materials_there(country_game):
    game = country_game
    seed_goods(game, personal={'lumber': 10})
    before = stock(game).get('lumber', 0)
    with freeze_time(game['start']):
        jobs = wall(game, empty_land(game), 2, source='personal')
    assert {job['source'] for job in jobs} == {'personal'}
    tournament = fresh(game)
    assert tournament.state['players'][str(game['alice'].pk)]['inventory']['lumber'] == 0
    assert tournament.state['tribes'][0]['inventory'].get('lumber', 0) == before


@pytest.mark.parametrize(
    ('failure', 'reason'),
    [
        ('materials', 'Not enough lumber in the warehouse'),
        ('overlap', 'already occupied'),
        ('taken', 'already occupied'),
        ('outside', 'inside this plot'),
        ('queue', '24-hour queue'),
        ('foreign', 'owned by your country'),
        ('facility', 'can have only one'),
        ('town', 'Another cannot be built'),
        ('goods', 'valid item'),
    ],
)
def test_an_order_is_queued_whole_or_not_at_all(country_game, failure, reason):
    game = country_game
    seed_goods(game, inventory={'lumber': 12 if failure == 'materials' else 1000, 'stone': 500, 'timber': 500})
    plot = empty_land(game)
    order = {'item': 'barricade', 'plot_id': plot['id'], 'tiles': row(0, 3), 'source': 'tribe'}
    if failure == 'overlap':
        order['tiles'] = spots((0, 0), (1, 0), (0, 0))
    elif failure == 'taken':
        stand(game, plot, 'barricade', 2, 0)
    elif failure == 'outside':
        order['tiles'] = spots((14, 0), (15, 0), (16, 0))
        reason = 'from 0 to 15'
    elif failure == 'queue':
        # 36 barricades take 24 hours
        order['tiles'] = [*row(0, 16), *row(1, 16), *row(2, 5)]
    elif failure == 'foreign':
        order['plot_id'] = next(p['id'] for p in fresh(game).state['plots'] if p['tribe_id'] == 2)
    elif failure == 'facility':
        order.update(item='furnace', tiles=spots((0, 0), (4, 0)))
        known = fresh(game).state['tribes'][0]['known_recipes']
        assert 'furnace' in known
    elif failure == 'town':
        order['item'] = 'warehouse'
    elif failure == 'goods':
        order['item'] = 'bread'
    before = (stock(game), standing_on(game, plot), fresh(game).state['jobs'], log(game))
    with freeze_time(game['start']), pytest.raises((ValidationError, PermissionDenied), match=reason):
        act(game, 'queue_builds', **order)
    assert (stock(game), standing_on(game, plot), fresh(game).state['jobs'], log(game)) == before
    assert not ActionReceipt.objects.filter(action='queue_builds').exists()


@pytest.mark.parametrize('tiles', [None, [], {}, 'all', [1], [[0, 0]], [{'tile_x': 0}], [{'tile_x': '0', 'tile_y': 0}]])
def test_an_order_names_its_tiles(country_game, tiles):
    game = country_game
    seed_goods(game, inventory={'lumber': 100})
    with freeze_time(game['start']), pytest.raises(ValidationError):
        act(game, 'queue_builds', item='barricade', plot_id=empty_land(game)['id'], tiles=tiles)
    assert fresh(game).state['jobs'] == []


def test_the_size_of_an_order_is_limited_and_served(country_game):
    game = country_game
    assert catalog()['bulk_limit'] == BULK_LIMIT
    tiles = spots(*[(i % TILE_SIZE, i // TILE_SIZE) for i in range(BULK_LIMIT + 1)])
    with freeze_time(game['start']), pytest.raises(ValidationError, match=f'from 1 to {BULK_LIMIT} places'):
        act(game, 'queue_builds', item='barricade', plot_id=empty_land(game)['id'], tiles=tiles)


def test_a_repeated_order_is_queued_once(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 100})
    order = {'item': 'barricade', 'plot_id': empty_land(game)['id'], 'tiles': row(0, 3)}
    request_id = '7d6bb0d8-07c4-4c93-9f3b-6f7d6ac2b0a1'
    with freeze_time(game['start']):
        act(game, 'queue_builds', request_id=request_id, **order)
        state = act(game, 'queue_builds', request_id=request_id, **order)
    assert len(state['jobs']) == 3
    assert stock(game)['lumber'] == 85


def test_finished_work_never_hides_work_that_is_still_to_be_done(country_game, monkeypatch):
    monkeypatch.setattr(services, 'RECENT_JOBS', 2)
    game = country_game
    citizen = add_citizen(game, 'mason')
    seed_goods(game, inventory={'lumber': 100})
    with freeze_time(game['start']):
        # A long gather is queued first, then a wall that is finished long before it
        field = next(p for p in fresh(game).state['plots'] if p['tribe_id'] == 1 and p['terrain'] == 'land')
        item = next(iter(services.world.resources(fresh(game), field)))
        state = act(game, 'queue_job', user=citizen, kind='gather', item=item, plot_id=field['id'], hours=24)
        gather = state['jobs'][-1]['id']
        walls = [job['id'] for job in wall(game, empty_land(game), 4)]
    with freeze_time(game['start'] + timedelta(hours=3)):
        jobs = services.get_state(game['alice'], game['tournament'].pk)['jobs']
    assert [job['id'] for job in jobs] == [gather, *walls[-2:]]


# Calling off


def test_several_sites_are_called_off_at_once(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 25}, personal={'lumber': 5})
    plot = empty_land(game)
    with freeze_time(game['start']):
        jobs = wall(game, plot, 5)
        pack = act(
            game,
            'queue_job',
            kind='build',
            item='barricade',
            plot_id=plot['id'],
            tile_x=0,
            tile_y=1,
            source='personal',
        )['jobs'][-1]
        before = len(log(game))
        state = act(game, 'cancel_builds', job_ids=[jobs[0]['id'], jobs[2]['id'], pack['id']])
        # What is left runs back to back from now
        left = [job for job in state['jobs'] if job['status'] in ('queued', 'working')]
        assert [job['id'] for job in left] == [jobs[1]['id'], jobs[3]['id'], jobs[4]['id']]
        assert [(parse_datetime(job['start_at']) - game['start']).total_seconds() / 60 for job in left] == [0, 40, 80]
        assert 'notice' not in state
    assert stock(game)['lumber'] == 10
    assert fresh(game).state['players'][str(game['alice'].pk)]['inventory']['lumber'] == 5
    assert set(standing_on(game, plot)) == {job['building_id'] for job in left}
    assert log(game)[before:] == [
        f'cancelled 3 barricades on {wording.plot_name(plot)}. '
        'The unused materials went back to their pack and the warehouse.'
    ]
    verify_accounting(fresh(game))


def test_a_site_finished_in_the_meantime_does_not_hold_up_the_others(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 15})
    plot = empty_land(game)
    with freeze_time(game['start']):
        ids = [job['id'] for job in wall(game, plot, 3)]
    with freeze_time(game['start'] + timedelta(minutes=41)):
        state = act(game, 'cancel_builds', job_ids=ids)
        assert state['notice'] == 'Cancelled 2 of 3. The other was no longer under construction.'
        assert [entity['status'] for entity in standing_on(game, plot).values()] == ['ready']
        assert stock(game)['lumber'] == 10
        with pytest.raises(ValidationError, match='already complete or cancelled'):
            act(game, 'cancel_builds', job_ids=ids)


def test_only_the_builder_calls_off_their_own_sites(country_game):
    game = country_game
    citizen = add_citizen(game, 'mason')
    seed_goods(game, inventory={'lumber': 50, 'wheat': 4})
    plot = empty_land(game)
    with freeze_time(game['start']):
        ids = [job['id'] for job in wall(game, plot, 2, user=citizen)]
        with pytest.raises(PermissionDenied, match='Only the player doing the work'):
            act(game, 'cancel_builds', job_ids=ids)
        with pytest.raises(ValidationError, match='different IDs'):
            act(game, 'cancel_builds', user=citizen, job_ids=[ids[0], ids[0]])
        for wrong in (None, [], ids[0], [str(ids[0])], [True], [0]):
            with pytest.raises(ValidationError, match='different IDs'):
                act(game, 'cancel_builds', user=citizen, job_ids=wrong)
        with pytest.raises(NotFound):
            act(game, 'cancel_builds', user=citizen, job_ids=[ids[0], 999_999])
        craft = act(game, 'queue_job', user=citizen, kind='craft', item='bread', quantity=1)['jobs'][-1]['id']
        with pytest.raises(ValidationError, match='under construction'):
            act(game, 'cancel_builds', user=citizen, job_ids=[ids[0], craft])
    assert len(standing_on(game, plot)) == 2


# Moving


def test_a_group_of_weapons_shifts_and_trades_places(country_game):
    game = country_game
    plot = empty_land(game)
    rams = [stand(game, plot, 'battering_ram', x, 0) for x in (0, 2, 4)]
    before = len(log(game))
    moves = [{'unit_id': unit_id, 'tile_x': x, 'tile_y': 1} for unit_id, x in zip(rams, (1, 3, 5))]
    with freeze_time(game['start']):
        # Every destination but the last is ground another of them is about to leave
        act(game, 'move_units', plot_id=plot['id'], moves=moves)
        assert corners(game, plot, rams) == [(1, 1), (3, 1), (5, 1)]
        trade = [
            {'unit_id': rams[0], 'tile_x': 3, 'tile_y': 1},
            {'unit_id': rams[1], 'tile_x': 1, 'tile_y': 1},
        ]
        act(game, 'move_units', plot_id=plot['id'], moves=trade)
        assert corners(game, plot, rams) == [(3, 1), (1, 1), (5, 1)]
        # Setting them down where they stand is no move, so it is not recorded
        act(game, 'move_units', plot_id=plot['id'], moves=trade)
    where = wording.plot_name(plot)
    assert log(game)[before:] == [f'moved 3 battering rams to {where}.', f'moved 2 battering rams to {where}.']


def test_weapons_from_several_plots_gather_on_one(country_game):
    game = country_game
    first = empty_land(game)
    ram = stand(game, first, 'battering_ram', 0, 0)
    second = empty_land(game)
    catapult = stand(game, second, 'catapult', 5, 5)
    target = empty_land(game)
    moves = [{'unit_id': ram, 'tile_x': 3, 'tile_y': 3}, {'unit_id': catapult, 'tile_x': 5, 'tile_y': 3}]
    with freeze_time(game['start']):
        state = act(game, 'move_units', plot_id=target['id'], moves=moves)
    assert {unit['plot_id'] for unit in state['units']} == {target['id']}
    assert corners(game, target, [ram, catapult]) == [(3, 3), (5, 3)]
    assert standing_on(game, first) == standing_on(game, second) == {}
    assert log(game)[-1] == f'moved a battering ram and a catapult to {wording.plot_name(target)}.'


@pytest.mark.parametrize(
    'failure', ['taken', 'overlap', 'outside', 'defense', 'listed', 'site', 'foreign', 'twice', 'citizen']
)
def test_weapons_move_together_or_not_at_all(country_game, failure):
    game = country_game
    citizen = add_citizen(game, 'gunner')
    plot = empty_land(game)
    rams = [stand(game, plot, 'battering_ram', x, 0) for x in (0, 2)]
    stand(game, plot, 'barricade', 9, 9)
    moves = [{'unit_id': rams[0], 'tile_x': 5, 'tile_y': 5}, {'unit_id': rams[1], 'tile_x': 7, 'tile_y': 5}]
    user, target = None, plot['id']
    if failure == 'taken':
        moves[1].update(tile_x=8, tile_y=8)
    elif failure == 'overlap':
        moves[1].update(tile_x=6)
    elif failure == 'outside':
        moves[1].update(tile_x=15)
    elif failure == 'defense':
        moves[1]['unit_id'] = stand(game, plot, 'barricade', 12, 12)
    elif failure == 'listed':
        moves[1]['unit_id'] = stand(game, plot, 'battering_ram', 12, 12, listing_id=1)
    elif failure == 'site':
        moves[1]['unit_id'] = stand(game, plot, 'battering_ram', 12, 12, status='constructing')
    elif failure == 'foreign':
        target = next(p['id'] for p in fresh(game).state['plots'] if p['tribe_id'] == 2 and p['terrain'] == 'land')
    elif failure == 'twice':
        moves[1]['unit_id'] = rams[0]
    elif failure == 'citizen':
        user = citizen
    before = standing_on(game, plot)
    with freeze_time(game['start']), pytest.raises((ValidationError, PermissionDenied)):
        act(game, 'move_units', user=user, plot_id=target, moves=moves)
    assert standing_on(game, plot) == before


def test_a_weapon_under_attack_holds_its_group_in_place(attack_game):  # noqa: F811
    game = attack_game
    weapon = place(game, 'battering_ram')
    target = place(game, 'catapult', enemy=True)
    with freeze_time(game['start']):
        launch(game, target, weapon)
        moves = [{'unit_id': target, 'tile_x': 4, 'tile_y': 8}]
        with pytest.raises(ValidationError, match='pins this target'):
            act(game, 'move_units', user=game['bob'], plot_id=game['target_plot'], moves=moves)
        with pytest.raises(ValidationError, match='pins this target'):
            act(game, 'demolish_buildings', user=game['bob'], plot_id=game['target_plot'], building_ids=[target])


# Demolishing


def test_the_leader_demolishes_several_things_at_once(country_game):
    game = country_game
    citizen = add_citizen(game, 'sapper')
    plot = empty_land(game)
    walls = [stand(game, plot, 'stone_wall', x, 0) for x in range(3)]
    ram = stand(game, plot, 'battering_ram', 5, 5)
    kept = stand(game, plot, 'stone_wall', 3, 0)
    goods = stock(game)
    with freeze_time(game['start']):
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'demolish_buildings', user=citizen, plot_id=plot['id'], building_ids=walls)
        act(game, 'demolish_buildings', plot_id=plot['id'], building_ids=[*walls, ram])
    assert list(standing_on(game, plot)) == [kept]
    assert stock(game) == goods
    where = wording.plot_name(plot)
    assert log(game)[-1] == f'demolished 3 stone walls and a battering ram on {where}. Nothing was refunded.'


def test_one_thing_that_may_not_go_keeps_all_of_them_standing(country_game):
    game = country_game
    plot = empty_land(game)
    ids = [stand(game, plot, 'barricade', 0, 0), stand(game, plot, 'house', 4, 4)]
    with freeze_time(game['start']):
        with pytest.raises(ValidationError, match='cannot be demolished'):
            act(game, 'demolish_buildings', plot_id=plot['id'], building_ids=ids)
        with pytest.raises(NotFound):
            act(game, 'demolish_buildings', plot_id=plot['id'], building_ids=[ids[0], 999_999])
        with pytest.raises(PermissionDenied, match='owned by your country'):
            foreign = next(p['id'] for p in fresh(game).state['plots'] if p['tribe_id'] == 2)
            act(game, 'demolish_buildings', plot_id=foreign, building_ids=[ids[0]])
    assert list(standing_on(game, plot)) == ids


def test_several_things_are_named_in_plain_english():
    plot, sea = {'terrain': 'land', 'x': 2, 'y': 3}, {'terrain': 'sea', 'x': 0, 'y': 0}
    assert wording.standing([('barricade', plot)]) == 'a barricade on Land (3, 4)'
    rows = [('tank_traps', plot), ('tank_traps', plot), ('fortress', plot), ('dock', sea)]
    assert wording.standing(rows) == '2 tank traps and a fortress on Land (3, 4) and a dock on Sea (1, 1)'
    assert wording.plural('trench_and_barbed_wire') == 'trenches and barbed wire'
    assert wording.plural('sea_mines') == 'sea mines'
    assert wording.amount('rocket_artillery', 3) == '3 rocket artillery'
