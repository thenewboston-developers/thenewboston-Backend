"""A plot's reading tells the citizens of the country that holds it what lies in its ground, and nobody else."""

from datetime import timedelta

from freezegun import freeze_time

from thenewboston.tribes import services, world
from thenewboston.tribes.models import PlotState
from thenewboston.tribes.rules import FINITE

from .test_country_economy import act, add_citizen, fresh, land, resource_plot, seed_goods


def read(game, plot, *, user=None, at=None):
    with freeze_time(at or game['start']):
        return services.get_plot(user or game['alice'], game['tournament'].pk, plot['id'])


def deposit_at(detail, tile):
    return next(
        entry
        for entry in detail['deposits']
        if entry['x'] <= tile['x'] < entry['x'] + entry['size'] and entry['y'] <= tile['y'] < entry['y'] + entry['size']
    )


def test_own_plot_lists_every_deposit_in_its_ground(country_game):
    game = country_game
    plot = land(game)
    detail = read(game, plot)
    tiles, veins = world.layout(fresh(game), plot)
    deposits = detail['deposits']
    # Sixteen blocks of four by four tiles cover the plot, and the trace deposits are left out
    assert sorted((entry['x'], entry['y']) for entry in deposits) == [
        (x, y) for x in range(0, 16, 4) for y in range(0, 16, 4)
    ]
    assert all(entry['size'] == 4 for entry in deposits)
    for entry in deposits:
        vein = veins[f'{entry["x"] // 4}:{entry["y"] // 4}']
        assert entry['resource'] == vein['resource']
        assert entry['capacity'] == vein['capacity']
        # Nothing has been taken yet, so every deposit is as full as it began
        assert entry['remaining'] == vein['capacity']
        assert entry['renewable'] == (vein['resource'] not in FINITE)
        assert entry['regrowth'] == (round(vein['regrowth'], 2) if entry['renewable'] else 0)
        assert (entry['draw'], entry['gatherers'], entry['buildings']) == (0, [], 0)
    # One deposit of each resource is the one a gather on the plot works: the first, as `queue_job` chooses it
    for resource in {entry['resource'] for entry in deposits}:
        worked = [entry for entry in deposits if entry['resource'] == resource and entry['by_hand']]
        first = world.gather_deposit(fresh(game), plot, resource)
        assert [(entry['x'] // 4, entry['y'] // 4) for entry in worked] == [tuple(map(int, first['id'].split(':')))]


def test_gatherers_show_on_the_deposit_they_work_and_it_runs_down(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'stone')
    citizen = add_citizen(game, 'second_gatherer')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='stone', hours=1, plot_id=plot['id'])
        act(game, 'queue_job', user=citizen, kind='gather', item='stone', hours=1, plot_id=plot['id'])
    detail = read(game, plot)
    worked = next(entry for entry in detail['deposits'] if entry['resource'] == 'stone' and entry['by_hand'])
    assert worked['gatherers'] == sorted([game['alice'].pk, citizen.pk])
    # Two gatherers without tools take ten an hour each
    assert worked['draw'] == 20
    assert worked['regrowth'] == 0 and not worked['renewable']
    others = [entry for entry in detail['deposits'] if entry is not worked]
    assert all(entry['gatherers'] == [] and entry['draw'] == 0 for entry in others)
    later = read(game, plot, at=game['start'] + timedelta(hours=1))
    after = next(entry for entry in later['deposits'] if entry['resource'] == 'stone' and entry['by_hand'])
    # Stone does not grow back: what was there at the start stays the measure of what is left
    assert after['capacity'] == worked['capacity']
    assert after['remaining'] == worked['capacity'] - 20
    assert after['gatherers'] == [] and after['draw'] == 0


def test_an_empty_renewable_deposit_gives_up_only_what_grows_back(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    tournament = fresh(game)
    vein = world.gather_deposit(tournament, plot, 'timber')
    row, _ = PlotState.objects.get_or_create(tournament=tournament, plot_id=plot['id'])
    row.deposits[vein['id']] = 0
    row.save()
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    worked = next(entry for entry in read(game, plot)['deposits'] if entry['resource'] == 'timber' and entry['by_hand'])
    assert worked['remaining'] == 0
    assert worked['regrowth'] == round(vein['regrowth'], 2)
    assert worked['draw'] == min(10, worked['regrowth'])


def test_a_production_building_shows_on_the_deposit_it_draws_on(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'iron_ore')
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    with freeze_time(game['start']):
        built = act(
            game, 'queue_job', kind='build', item='iron_mine', plot_id=plot['id'], tile_x=tile['x'], tile_y=tile['y']
        )
        # A site still being built takes nothing out of the ground
        assert deposit_at(read(game, plot), tile)['buildings'] == 0
        act(game, 'speed_up', job_id=built['jobs'][-1]['id'])
    detail = read(game, plot)
    tournament = fresh(game)
    row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
    vein = world.deposit_for(tournament, plot, row.buildings[0])
    x, y = (int(part) * 4 for part in vein['id'].split(':'))
    mined = next(entry for entry in detail['deposits'] if (entry['x'], entry['y']) == (x, y))
    assert mined['buildings'] == 1
    assert mined['gatherers'] == []
    assert mined['draw'] == detail['buildings'][0]['rate']
    assert sum(entry['buildings'] for entry in detail['deposits']) == 1


def test_only_citizens_of_the_holding_country_are_told(country_game, api_client_bucky):
    game = country_game
    tournament = fresh(game)
    plot = land(game)
    unclaimed = next(entry for entry in tournament.state['plots'] if entry['tribe_id'] is None)
    # Another country's citizen, on this country's land and on land nobody holds
    assert read(game, plot, user=game['bob'])['deposits'] is None
    assert read(game, unclaimed)['deposits'] is None
    assert read(game, unclaimed, user=game['bob'])['deposits'] is None
    # A spectator
    assert read(game, plot, user=game['admin'])['deposits'] is None
    with freeze_time(game['start']):
        assert services.get_plot(None, tournament.pk, plot['id'])['deposits'] is None
        response = api_client_bucky.get(f'/api/tribes/plots/{plot["id"]}', {'tournament_id': tournament.pk})
    assert response.status_code == 200
    assert len(response.data['deposits']) == 16
    assert all(set(tile) == {'x', 'y', 'terrain'} for tile in response.data['tiles'])
