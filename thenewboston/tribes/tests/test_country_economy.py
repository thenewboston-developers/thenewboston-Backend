"""Country game economic invariants through the real action transaction boundary."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.tribes import services, world
from thenewboston.tribes.accounting import verify_accounting
from thenewboston.tribes.accounting_models import TournamentRevenueTransfer, TribesControl
from thenewboston.tribes.models import ActionReceipt, Activity, PlotState
from thenewboston.wallets.models import Wallet


@pytest.fixture
def country_game(bucky_tnb_wallet, dmitry_tnb_wallet, monkeypatch):
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    start = timezone.now() + timedelta(hours=1)
    tournament = services.create_tournament(title='Countries', starts_at=start, max_players=100, actor=admin)
    alice, bob = bucky_tnb_wallet.owner, dmitry_tnb_wallet.owner
    services.create_country(tournament.pk, country_code='US', actor=admin)
    services.create_country(tournament.pk, country_code='IN', actor=admin)
    for user, country_id in ((alice, 1), (bob, 2)):
        services.add_participant(tournament.pk, user.pk, actor=admin)
        services.assign_participant(tournament.pk, user.pk, country_id, actor=admin)
    with freeze_time(start):
        services.advance_tournament(tournament.pk)
    tournament.refresh_from_db()
    return {
        'tournament': tournament,
        'alice': alice,
        'bob': bob,
        'start': start,
        'admin': admin,
        'alice_wallet': bucky_tnb_wallet,
    }


def act(game, name, user=None, request_id=None, **data):
    return services.perform_action(
        user or game['alice'],
        {'action': name, 'tournament_id': game['tournament'].pk, 'request_id': str(request_id or uuid4()), **data},
    )


def fresh(game):
    game['tournament'].refresh_from_db()
    if hasattr(game['tournament'], '_world_rows'):
        del game['tournament']._world_rows
    if hasattr(game['tournament'], '_tile_layouts'):
        del game['tournament']._tile_layouts
    return game['tournament']


def seed_goods(game, inventory=None, personal=None):
    tournament = fresh(game)
    if inventory:
        tournament.state['tribes'][0]['inventory'].update(inventory)
    if personal:
        tournament.state['players'][str(game['alice'].pk)]['inventory'].update(personal)
    tournament.save(update_fields=['state'])


def land(game):
    return next(p for p in game['tournament'].state['plots'] if p['tribe_id'] == 1 and p['terrain'] == 'land')


def resource_plot(game, item):
    tournament = fresh(game)
    for plot in tournament.state['plots']:
        if plot['tribe_id'] != 1:
            continue
        tiles, veins = world.layout(tournament, plot)
        tile = next((t for t in tiles if veins[t['vein_id']]['resource'] == item), None)
        if tile:
            return plot, tile
    raise AssertionError(f'No {item} in US')


def test_world_tiles_are_repeatable_and_secret_while_state_stays_small(country_game):
    game = country_game
    tournament = fresh(game)
    plot = land(game)
    stored = PlotState.objects.filter(tournament=tournament).count()
    first = services.get_plot(game['alice'], tournament.pk, plot['id'])
    second = services.get_plot(game['alice'], tournament.pk, plot['id'])
    assert first['tiles'] == second['tiles']
    assert len(first['tiles']) == 256
    assert all(set(tile) == {'x', 'y', 'terrain'} for tile in first['tiles'])
    assert all('tiles' not in p for p in tournament.state['plots'])
    # Only the two capitals are stored, for their founding houses. Reading a plot stores nothing.
    assert PlotState.objects.filter(tournament=tournament).count() == stored == 2
    response = services.get_state(game['alice'], tournament.pk)
    assert 'world_seed' not in response
    assert len(response['plots']) == 72 * 36
    assert any(p['country_code'] == 'CA' and p['tribe_id'] is None for p in response['plots'])


def test_state_tells_citizens_which_resources_their_own_plots_hold(country_game):
    game = country_game
    tournament = fresh(game)
    state = services.get_state(game['alice'], tournament.pk)
    own = [plot for plot in state['plots'] if plot['tribe_id'] == 1]
    assert own and all(sum(plot['resources'].values()) == 256 for plot in own)
    assert all('resources' not in plot for plot in state['plots'] if plot['tribe_id'] != 1)
    # The counts say no more than the plot's own tiles, which anyone may read
    plot = land(game)
    counts = next(entry for entry in state['plots'] if entry['id'] == plot['id'])['resources']
    terrain = {name: row['resource'] for name, row in services.catalog()['land'].items()}
    tiles = services.get_plot(game['alice'], tournament.pk, plot['id'])['tiles']
    assert counts == {resource: sum(terrain[tile['terrain']] == resource for tile in tiles) for resource in set(counts)}
    assert sum(counts.values()) == len(tiles)
    assert all(entry['resources'] == {'fish': 256} for entry in own if entry['terrain'] == 'sea')
    # Every resource the state names can be gathered there, and one it leaves out cannot
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item=next(iter(counts)), hours=1, plot_id=plot['id'])
        with pytest.raises(ValidationError, match='present on this plot'):
            act(game, 'queue_job', kind='gather', item='fish', hours=1, plot_id=plot['id'])
    # A signed-out reader belongs to no country and learns nothing extra
    public = services.get_state(None, tournament.pk)
    assert all('resources' not in entry for entry in public['plots'])


def test_personal_sell_escrow_and_reservations_keep_pack_full(country_game):
    game = country_game
    seed_goods(game, personal={'timber': 100})
    with freeze_time(game['start']):
        result = act(game, 'create_listing', kind='sell', item='timber', quantity=40, price=1, account='personal')
        assert result['viewer']['storage']['used'] == 100
        assert result['viewer']['inventory']['timber'] == 60
        listing = next(entry for entry in result['listings'] if entry['user_id'] == game['alice'].pk)
        with pytest.raises(ValidationError, match='room'):
            act(game, 'transfer_items', item='bread', quantity=1, source='tribe', destination='personal')
        queued = act(
            game,
            'queue_job',
            kind='craft',
            item='lumber',
            quantity=10,
            plot_id=land(game)['id'],
            source='personal',
            destination='personal',
        )
        assert queued['viewer']['storage']['used'] == 100
        assert not queued['jobs'][-1]['storage_warning']  # consumption frees room for finished lumber
        act(game, 'cancel_job', job_id=queued['jobs'][-1]['id'])
        result = act(game, 'cancel_listing', listing_id=listing['id'])
        assert result['viewer']['storage']['used'] == 100
        assert result['viewer']['inventory']['timber'] == 100


def test_buyer_space_checked_without_charging_wallet(country_game):
    game = country_game
    seed_goods(game, personal={'stone': 100})
    with freeze_time(game['start']):
        before = game['alice_wallet'].balance
        listing = next(entry for entry in game['tournament'].state['listings'] if entry['item'] == 'timber')
        with pytest.raises(ValidationError, match='room'):
            act(game, 'fill_listing', listing_id=listing['id'], quantity=1, account='personal')
        game['alice_wallet'].refresh_from_db()
        assert game['alice_wallet'].balance == before
        assert not ActionReceipt.objects.filter(tournament=game['tournament'], action='fill_listing').exists()


def test_tool_bonus_uses_carried_tool_each_elapsed_stretch(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'timber')
    seed_goods(game, personal={'axe': 1})
    with freeze_time(game['start']):
        result = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'], destination='tribe')
        assert result['jobs'][-1]['expected_amount'] == 40
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, 'create_listing', kind='sell', item='axe', quantity=1, price=5, account='personal')
    with freeze_time(game['start'] + timedelta(hours=2)):
        result = services.get_state(game['alice'], game['tournament'].pk)
        own = next(t for t in result['tribes'] if t['id'] == 1)
        assert own['inventory']['timber'] == 30
        assert result['viewer']['inventory']['axe'] == 0


def test_gather_overflow_records_loss(country_game):
    game = country_game
    seed_goods(game, personal={'stone': 100})
    plot, _ = resource_plot(game, 'timber')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'], destination='personal')
    with freeze_time(game['start'] + timedelta(hours=1)):
        result = services.get_state(game['alice'], game['tournament'].pk)
    assert result['viewer']['inventory'].get('timber', 0) == 0
    assert Activity.objects.filter(tournament=game['tournament'], text='lost 10 timber: their pack was full.').exists()


def test_building_storage_stops_and_partial_collection_leaves_remainder(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0, source='tribe')
    with freeze_time(game['start'] + timedelta(hours=20)):
        detail = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])
        building = detail['buildings'][0]
        assert building['stored'] == building['capacity'] == 100
        seed_goods(game, inventory={'wheat': 485, 'bread': 10})
        result = act(game, 'collect_building', plot_id=plot['id'], building_id=building['id'])
        detail = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])
        assert detail['buildings'][0]['stored'] == 95
        assert next(t for t in result['tribes'] if t['id'] == 1)['storage']['food']['used'] == 500


def houses(tournament, country_id):
    """Every house standing on a country's land, as (plot, building)."""
    owned = {p['id']: p for p in tournament.state['plots'] if p['tribe_id'] == country_id}
    return [
        (owned[row.plot_id], building)
        for row in PlotState.objects.filter(tournament=tournament, plot_id__in=owned).order_by('plot_id')
        for building in row.buildings
        if building['item'] == 'house'
    ]


def crowded_game(code, citizens):
    """A tournament that kicks off with this many citizens in one country."""
    TribesControl.objects.update_or_create(
        pk=1, defaults={'writes_enabled': True, 'processing_enabled': True, 'transition_completed': True}
    )
    admin = baker.make('users.User', is_staff=True, is_superuser=True)
    start = timezone.now() + timedelta(hours=1)
    tournament = services.create_tournament(title='Crowded', starts_at=start, max_players=100, actor=admin)
    services.create_country(tournament.pk, country_code=code, actor=admin)
    for user in baker.make('users.User', is_active=True, _quantity=citizens):
        services.add_participant(tournament.pk, user.pk, actor=admin)
        services.assign_participant(tournament.pk, user.pk, 1, actor=admin)
    with freeze_time(start):
        services.advance_tournament(tournament.pk)
    tournament.refresh_from_db()
    return tournament


def test_every_founding_citizen_starts_with_a_finished_house_on_the_capital(country_game):
    game = country_game
    tournament = fresh(game)
    for country in tournament.state['tribes']:
        capital = world.founding_plots(tournament.state['plots'], country)[0]
        assert country['shelter'] == len(country['members']) == 1
        [(plot, house)] = houses(tournament, country['id'])
        assert plot['id'] == capital['id']
        assert (house['x'], house['y'], house['size'], house['level'], house['status']) == (0, 0, 2, 1, 'ready')
    # The house is an ordinary building: it shows on the map and can be neither upgraded nor demolished
    capital = world.founding_plots(tournament.state['plots'], tournament.state['tribes'][0])[0]
    state = services.get_state(game['alice'], tournament.pk)
    assert next(p for p in state['plots'] if p['id'] == capital['id'])['buildings'] == ['house']
    [house] = services.get_plot(game['alice'], tournament.pk, capital['id'])['buildings']
    with freeze_time(game['start']):
        with pytest.raises(ValidationError, match='occupied'):
            act(game, 'queue_job', kind='build', item='farm', plot_id=capital['id'], tile_x=1, tile_y=1)
        with pytest.raises(ValidationError, match='houses'):
            act(game, 'demolish_building', plot_id=capital['id'], building_id=house['id'])
        with pytest.raises(ValidationError, match='houses do not upgrade'):
            act(game, 'queue_job', kind='upgrade', plot_id=capital['id'], building_id=house['id'])


def test_a_larger_country_starts_with_its_houses_together_and_clear_of_minerals(db):
    tournament = crowded_game('US', 7)
    country = tournament.state['tribes'][0]
    capital = world.founding_plots(tournament.state['plots'], country)[0]
    standing = houses(tournament, 1)
    assert country['shelter'] == len(country['members']) == len(standing) == 7
    assert {plot['id'] for plot, _ in standing} == {capital['id']}
    corners = [(house['x'], house['y']) for _, house in standing]
    assert corners[:4] == [(0, 0), (2, 0), (0, 2), (2, 2)]
    assert len(set(corners)) == 7 and len({house['id'] for _, house in standing}) == 7
    tiles, veins = world.layout(tournament, capital)
    mineral = {(t['x'], t['y']) for t in tiles if veins[t['vein_id']]['resource'] in world.FINITE}
    assert not any((x + dx, y + dy) in mineral for x, y in corners for dx in range(2) for dy in range(2))


def test_a_country_too_crowded_for_its_capital_houses_the_rest_on_its_other_land(db):
    # Venezuela has two land plots. Thirty houses fill the capital and go on to the other one.
    tournament = crowded_game('VE', 30)
    country = tournament.state['tribes'][0]
    capital, other = world.founding_plots(tournament.state['plots'], country)
    standing = houses(tournament, 1)
    # Every citizen has a house even where the land cannot show them all
    assert country['shelter'] == 30
    assert 4 < len(standing) <= 30
    assert {plot['id'] for plot, _ in standing} <= {capital['id'], other['id']}
    if len(standing) < 30 or any(plot['id'] == other['id'] for plot, _ in standing):
        row = PlotState.objects.get(tournament=tournament, plot_id=capital['id'])
        assert world.house_sites(tournament, capital, row) == []
    if len(standing) < 30:
        row = PlotState.objects.get(tournament=tournament, plot_id=other['id'])
        assert world.house_sites(tournament, other, row) == []
    for plot in (capital, other):
        taken = [
            (house['x'] + dx, house['y'] + dy)
            for owner, house in standing
            if owner['id'] == plot['id']
            for dx in range(2)
            for dy in range(2)
        ]
        assert len(taken) == len(set(taken))


def test_finished_house_cannot_demolish_and_overlap_is_reserved(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    plot = land(game)
    with freeze_time(game['start']):
        queued = act(
            game, 'queue_job', kind='build', item='house', plot_id=plot['id'], tile_x=0, tile_y=0, source='tribe'
        )
        with pytest.raises(ValidationError, match='occupied'):
            act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0, source='tribe')
        assert next(t for t in queued['tribes'] if t['id'] == 1)['shelter'] == 1
    with freeze_time(game['start'] + timedelta(hours=1)):
        result = services.get_state(game['alice'], game['tournament'].pk)
        # A finished house is a home for one more citizen
        assert next(t for t in result['tribes'] if t['id'] == 1)['shelter'] == 2
        with pytest.raises(ValidationError, match='houses'):
            act(game, 'demolish_building', plot_id=plot['id'], building_id=queued['jobs'][0]['building_id'])


@pytest.mark.parametrize(('item', 'goods'), [('barricade', {'lumber': 15}), ('stone_wall', {'stone_block': 30})])
def test_barricades_and_stone_walls_reserve_one_tile_each_on_neighbouring_tiles(country_game, item, goods):
    game = country_game
    seed_goods(game, inventory=goods)
    plot = land(game)

    def raise_one(x, y):
        act(game, 'queue_job', kind='craft', item=item, plot_id=plot['id'], tile_x=x, tile_y=y, source='tribe')

    with freeze_time(game['start']):
        raise_one(0, 0)
        raise_one(1, 0)
        raise_one(15, 15)
        with pytest.raises(ValidationError, match='occupied'):
            raise_one(1, 0)
        raised = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings']
        assert [(entity['item'], entity['x'], entity['y'], entity['size']) for entity in raised] == [
            (item, 0, 0, 1),
            (item, 1, 0, 1),
            (item, 15, 15, 1),
        ]


def test_speedup_only_construction_and_revenue_settles_once(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        build = act(
            game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0, source='tribe'
        )
        request_id = uuid4()
        result = act(game, 'speed_up', job_id=build['jobs'][0]['id'], request_id=request_id)
        retry = act(game, 'speed_up', job_id=build['jobs'][0]['id'], request_id=request_id)
        assert retry['viewer']['wallet_balance'] == result['viewer']['wallet_balance'] == 940
        job = act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][-1]
        with pytest.raises(ValidationError, match='construction'):
            act(game, 'speed_up', job_id=job['id'])
    with freeze_time(game['tournament'].ends_at):
        services.advance_tournament(game['tournament'].pk)
        services.advance_tournament(game['tournament'].pk)
    tournament = fresh(game)
    assert tournament.system_revenue == 60
    assert TournamentRevenueTransfer.objects.get(tournament=tournament).amount == 60
    assert verify_accounting(tournament) == 0


def test_hunger_spares_food_gathering(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'bread': 0})
    with freeze_time(game['start'] + timedelta(hours=1)):
        result = act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
        assert next(t for t in result['tribes'] if t['id'] == 1)['hungry']
    with freeze_time(game['start'] + timedelta(hours=2)):
        result = services.get_state(game['alice'], game['tournament'].pk)
        assert next(t for t in result['tribes'] if t['id'] == 1)['inventory']['timber'] == 5
        act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=land(game)['id'])
    with freeze_time(game['start'] + timedelta(hours=3)):
        result = services.get_state(game['alice'], game['tournament'].pk)
        assert next(t for t in result['tribes'] if t['id'] == 1)['inventory']['wheat'] == 10


def test_citizens_eat_three_meals_a_day_and_start_with_three_days_of_them(country_game):
    from copy import deepcopy

    from thenewboston.tribes.rules import catalog

    game = country_game
    assert catalog()['food_per_member_day'] == 3
    assert fresh(game).state['tribes'][0]['inventory']['bread'] == 9  # one citizen, three days
    add_citizen(game, 'second_mouth')
    seed_goods(game, inventory={'bread': 7})
    tournament = deepcopy(fresh(game))
    country = tournament.state['tribes'][0]
    services._produce(tournament, game['start'] + timedelta(hours=3))
    assert country['inventory']['bread'] == 7  # two citizens owe a quarter of a meal an hour
    services._produce(tournament, game['start'] + timedelta(hours=4))
    assert country['inventory']['bread'] == 6
    services._produce(tournament, game['start'] + timedelta(days=1))
    assert country['inventory']['bread'] == 1
    assert not country['hungry']
    services._produce(tournament, game['start'] + timedelta(days=1, hours=4))
    assert country['inventory']['bread'] == 0
    assert country['hungry']


def test_mine_exhausts_shared_deposit_and_upgrade_does_not_refill(country_game):
    game = country_game
    plot, tile = resource_plot(game, 'iron_ore')
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    with freeze_time(game['start']):
        built = act(
            game, 'queue_job', kind='build', item='iron_mine', plot_id=plot['id'], tile_x=tile['x'], tile_y=tile['y']
        )
        act(game, 'speed_up', job_id=built['jobs'][-1]['id'])
        tournament = fresh(game)
        row = PlotState.objects.get(tournament=tournament, plot_id=plot['id'])
        vein = world.deposit_for(tournament, plot, row.buildings[0])
        row.deposits[vein['id']] = 3
        row.save()
    with freeze_time(game['start'] + timedelta(hours=1)):
        detail = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])
        assert detail['buildings'][0]['stored'] == 3
        assert detail['buildings'][0]['remaining_seconds'] == 0
        act(game, 'queue_job', kind='upgrade', plot_id=plot['id'], building_id=detail['buildings'][0]['id'])
    with freeze_time(game['start'] + timedelta(hours=5)):
        detail = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])
        assert detail['buildings'][0]['level'] == 2
        assert detail['buildings'][0]['stored'] == 3
        assert detail['buildings'][0]['remaining_seconds'] == 0


def add_citizen(game, username):
    from thenewboston.tribes.models import TournamentParticipant

    user = baker.make('users.User', username=username, is_active=True)
    tournament = fresh(game)
    services._player(tournament.state, user)
    tournament.state['tribes'][0]['members'].append({'id': user.pk, 'username': user.username})
    tournament.state['tribes'][0]['shelter'] += 1
    TournamentParticipant.objects.create(tournament=tournament, user=user)
    tournament.save(update_fields=['state'])
    return user


def test_no_limit_on_gatherers_sharing_a_deposit(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    citizens = [add_citizen(game, f'citizen{i}') for i in range(6)]
    with freeze_time(game['start']):
        for user in citizens:
            act(game, 'queue_job', user=user, kind='gather', item='timber', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert next(t for t in state['tribes'] if t['id'] == 1)['inventory']['timber'] == 60


def test_cancellation_releases_footprint_without_a_house_and_own_materials_return(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 100, 'stone': 100})
    plot = land(game)
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='build', item='house', plot_id=plot['id'], tile_x=0, tile_y=0)
        job = state['jobs'][-1]
        act(game, 'cancel_job', job_id=job['id'])
        assert services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings'] == []
        state = act(game, 'queue_job', kind='build', item='house', plot_id=plot['id'], tile_x=0, tile_y=0)
        assert next(t for t in state['tribes'] if t['id'] == 1)['shelter'] == 1
        assert next(t for t in state['tribes'] if t['id'] == 1)['inventory']['timber'] == 80


def test_removal_returns_country_reserves_but_loses_pack_reserves(country_game):
    game = country_game
    citizen = add_citizen(game, 'builder')
    seed_goods(game, inventory={'timber': 40, 'stone': 40})
    tournament = fresh(game)
    tournament.state['players'][str(citizen.pk)]['inventory'] = {'timber': 20, 'stone': 20, 'axe': 1}
    tournament.save(update_fields=['state'])
    plot = land(game)
    with freeze_time(game['start']):
        act(
            game,
            'queue_job',
            user=citizen,
            kind='build',
            item='house',
            plot_id=plot['id'],
            tile_x=0,
            tile_y=0,
            source='tribe',
        )
        act(
            game,
            'queue_job',
            user=citizen,
            kind='build',
            item='house',
            plot_id=plot['id'],
            tile_x=2,
            tile_y=0,
            source='personal',
        )
        listing = act(
            game, 'create_listing', user=citizen, kind='sell', item='axe', quantity=1, price=10, account='personal'
        )
        listing_id = next(entry['id'] for entry in listing['listings'] if entry['user_id'] == citizen.pk)
    with freeze_time(game['start'] + timedelta(minutes=30)):
        act(game, 'remove_member', user_id=citizen.pk)
        result = services.get_state(citizen, game['tournament'].pk)
        assert result['viewer']['tribe_id'] is None
        assert result['viewer']['inventory']['timber'] == 0
        assert result['viewer']['storage']['used'] == 1  # personal sale still reserves the axe
        assert any(entry['id'] == listing_id for entry in result['listings'])
        own = next(t for t in services.get_state(game['alice'], game['tournament'].pk)['tribes'] if t['id'] == 1)
        assert own['inventory']['timber'] == own['inventory']['stone'] == 40
        assert own['shelter'] == 2
        assert services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings'] == []
        with pytest.raises(PermissionDenied):
            act(game, 'treasury_withdraw', user=citizen, amount=1)


def test_claim_adjacency_and_cancel_refund(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 20, 'stone': 20, 'bread': 10})
    tournament = fresh(game)
    homes = [p for p in tournament.state['plots'] if p['tribe_id'] == 1]
    near = next(
        p
        for p in tournament.state['plots']
        if p['tribe_id'] is None and any(services.distance(p, h) == 1 for h in homes)
    )
    far = next(
        p
        for p in tournament.state['plots']
        if p['tribe_id'] is None and all(services.distance(p, h) > 1 for h in homes)
    )
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=100)
        with pytest.raises(ValidationError, match='touch'):
            act(game, 'purchase_land', plot_id=far['id'])
        state = act(game, 'purchase_land', plot_id=near['id'])
        own = next(t for t in state['tribes'] if t['id'] == 1)
        assert own['treasury'] == 0
        assert own['storage']['materials']['used'] == 40  # claim ingredients still occupy country storage
        state = act(game, 'cancel_job', job_id=state['jobs'][-1]['id'])
        own = next(t for t in state['tribes'] if t['id'] == 1)
        assert own['treasury'] == 100
        assert own['inventory']['lumber'] == own['inventory']['stone'] == 20
        assert fresh(game).system_revenue == 0
        verify_accounting(game['tournament'])


def test_only_leader_manages_and_lists_weapons(country_game):
    game = country_game
    citizen = add_citizen(game, 'weaponsmith')
    seed_goods(game, inventory={'lumber': 10, 'leather': 10})
    plot = land(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='craft', item='scorpion', plot_id=plot['id'], tile_x=0, tile_y=0)
    with freeze_time(game['start'] + timedelta(minutes=20)):
        result = services.get_state(citizen, game['tournament'].pk)
        unit = result['units'][0]
        assert unit['plot_id'] is None
        assert unit['x'] is None and unit['y'] is None
        assert services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings'] == []
        with pytest.raises(PermissionDenied, match='leader'):
            act(game, 'deploy', user=citizen, unit_id=unit['id'], plot_id=plot['id'], tile_x=2, tile_y=0)
        with pytest.raises(PermissionDenied, match='leader'):
            act(
                game,
                'create_listing',
                user=citizen,
                kind='sell',
                item='scorpion',
                quantity=1,
                price=10,
                account='tribe',
                unit_id=unit['id'],
            )
        act(game, 'deploy', unit_id=unit['id'], plot_id=plot['id'], tile_x=2, tile_y=0)
        state = act(
            game,
            'create_listing',
            kind='sell',
            item='scorpion',
            quantity=1,
            price=10,
            account='tribe',
            unit_id=unit['id'],
        )
        assert state['units'] == []
        listing = next(entry for entry in state['listings'] if entry.get('unit_id') == unit['id'])
        with pytest.raises(PermissionDenied):
            act(game, 'cancel_listing', user=citizen, listing_id=listing['id'])
        state = act(game, 'cancel_listing', listing_id=listing['id'])
        assert state['units'][0]['x'] == 2
        assert state['units'][0]['target_id'] is None


def test_any_current_member_can_cancel_country_goods_listing(country_game):
    game = country_game
    citizen = add_citizen(game, 'merchant')
    seed_goods(game, inventory={'timber': 20})
    with freeze_time(game['start']):
        state = act(game, 'create_listing', kind='sell', item='timber', quantity=20, price=1, account='tribe')
        listing = next(entry for entry in state['listings'] if entry['user_id'] == game['alice'].pk)
        state = act(game, 'cancel_listing', user=citizen, listing_id=listing['id'])
        assert next(t for t in state['tribes'] if t['id'] == 1)['inventory']['timber'] == 20


def test_frequent_polling_does_not_change_hourly_gathering_yield(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    from copy import deepcopy

    once = deepcopy(fresh(game))
    frequent = deepcopy(fresh(game))
    services._produce(once, game['start'] + timedelta(hours=1))
    for minute in range(10, 61, 10):
        services._produce(frequent, game['start'] + timedelta(minutes=minute))
    assert once.state['tribes'][0]['inventory']['timber'] == 10
    assert frequent.state['tribes'][0]['inventory']['timber'] == 10
    assert frequent.state['tribes'][0]['inventory']['bread'] == once.state['tribes'][0]['inventory']['bread']


def test_storage_demolition_cannot_orphan_committed_goods(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        queued = act(game, 'queue_job', kind='build', item='warehouse', plot_id=plot['id'], tile_x=0, tile_y=0)
        act(game, 'speed_up', job_id=queued['jobs'][-1]['id'])
        seed_goods(game, inventory={'stone': 1400})
        listing = act(game, 'create_listing', kind='sell', item='stone', quantity=1400, price=1, account='tribe')
        assert next(t for t in listing['tribes'] if t['id'] == 1)['storage']['materials']['used'] == 1400
        with pytest.raises(ValidationError, match='remaining country storage'):
            act(game, 'demolish_building', plot_id=plot['id'], building_id=queued['jobs'][-1]['building_id'])


def test_reordering_queued_work_preserves_reservations_and_rejects_started_work(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'animal_hide': 10})
    plot = land(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])
        second = act(game, 'queue_job', kind='craft', item='lumber', quantity=2, plot_id=plot['id'])['jobs'][-1]
        third = act(game, 'queue_job', kind='craft', item='leather', quantity=2, plot_id=plot['id'])['jobs'][-1]
        state = act(game, 'move_job', job_id=third['id'], before_job_id=second['id'])
        jobs = {j['id']: j for j in state['jobs']}
        assert jobs[third['id']]['start_at'] == second['start_at']
        assert jobs[second['id']]['end_at'] == third['end_at']
        assert next(t for t in state['tribes'] if t['id'] == 1)['storage']['materials']['used'] == 30
        with pytest.raises(ValidationError, match='not started'):
            act(game, 'move_job', job_id=state['jobs'][0]['id'])
        with pytest.raises(PermissionDenied):
            act(game, 'move_job', user=game['bob'], job_id=third['id'])


def job_by_id(state, job):
    return next(entry for entry in state['jobs'] if entry['id'] == job['id'])


def length(job):
    return parse_datetime(job['end_at']) - parse_datetime(job['start_at'])


def test_cancelling_work_pulls_the_work_behind_it_forward(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'animal_hide': 10})
    plot = land(game)
    with freeze_time(game['start']):
        first = act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][-1]
        second = act(game, 'queue_job', kind='craft', item='lumber', quantity=2, plot_id=plot['id'])['jobs'][-1]
        third = act(game, 'queue_job', kind='craft', item='leather', quantity=2, plot_id=plot['id'])['jobs'][-1]
        fourth = act(game, 'queue_job', kind='craft', item='lumber', quantity=3, plot_id=plot['id'])['jobs'][-1]
        state = act(game, 'cancel_job', job_id=second['id'])
        # The leather takes the cancelled lumber's place and the rest follows it, each as long as it was
        moved, last = job_by_id(state, third), job_by_id(state, fourth)
        assert moved['start_at'] == first['end_at']
        assert last['start_at'] == moved['end_at']
        assert (length(moved), length(last)) == (length(third), length(fourth))
        assert (moved['status'], last['status']) == ('queued', 'queued')
        assert job_by_id(state, first)['end_at'] == first['end_at']
        # Only the cancelled lumber's timber went back: the work that moved keeps its materials set aside
        own = next(t for t in state['tribes'] if t['id'] == 1)
        assert own['inventory']['timber'] == 14
        assert own['storage']['materials']['used'] == 30
    with freeze_time(game['start'] + timedelta(minutes=10)):
        # Cancelling the work under way starts the next job at once instead of leaving the player idle
        state = act(game, 'cancel_job', job_id=first['id'])
        moved, last = job_by_id(state, third), job_by_id(state, fourth)
        assert parse_datetime(moved['start_at']) == game['start'] + timedelta(minutes=10)
        assert moved['status'] == 'working'
        assert (last['start_at'], last['status']) == (moved['end_at'], 'queued')
        assert (length(moved), length(last)) == (length(third), length(fourth))


def test_paid_finish_pulls_the_work_behind_the_building_forward(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 40, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        build = act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)['jobs'][-1]
        craft = act(game, 'queue_job', kind='craft', item='lumber', quantity=2, plot_id=plot['id'])['jobs'][-1]
        assert craft['start_at'] == build['end_at']
    with freeze_time(game['start'] + timedelta(minutes=10)):
        state = act(game, 'speed_up', job_id=build['id'])
        moved = job_by_id(state, craft)
        assert parse_datetime(moved['start_at']) == game['start'] + timedelta(minutes=10)
        assert moved['status'] == 'working'
        assert length(moved) == length(craft)


def test_paid_finish_by_another_citizen_closes_the_gap_in_the_builders_queue(country_game):
    game = country_game
    citizen = add_citizen(game, 'builder')
    seed_goods(game, inventory={'timber': 40, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        gather = act(game, 'queue_job', user=citizen, kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][
            -1
        ]
        build = act(game, 'queue_job', user=citizen, kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)[
            'jobs'
        ][-1]
        craft = act(game, 'queue_job', user=citizen, kind='craft', item='lumber', quantity=2, plot_id=plot['id'])[
            'jobs'
        ][-1]
        own = act(game, 'queue_job', kind='gather', item='wheat', hours=2, plot_id=plot['id'])['jobs'][-1]
        waiting = act(game, 'queue_job', kind='craft', item='lumber', quantity=2, plot_id=plot['id'])['jobs'][-1]
        # A building that waits in the middle of the queue is finished, so the craft behind it follows the gathering
        state = act(game, 'speed_up', job_id=build['id'])
        moved = job_by_id(state, craft)
        assert moved['start_at'] == gather['end_at']
        assert (moved['status'], length(moved)) == ('queued', length(craft))
        assert job_by_id(state, gather)['end_at'] == gather['end_at']
        # The citizen who paid keeps their own queue as it was
        assert job_by_id(state, own)['end_at'] == own['end_at']
        assert job_by_id(state, waiting)['start_at'] == waiting['start_at']


def test_paid_finish_charges_for_the_wait_in_the_queue_and_never_more_than_the_price_agreed(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        gather = act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][-1]
        state = act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)
        build = state['jobs'][-1]
        # The farm takes an hour and waits an hour for the gathering, and a paid finish skips both
        assert (build['start_at'], length(build)) == (gather['end_at'], timedelta(hours=1))
        assert build['speed_up_price'] == 120
    with freeze_time(game['start'] + timedelta(seconds=30)):
        # A started minute counts as a whole one
        assert job_by_id(services.get_state(game['alice'], game['tournament'].pk), build)['speed_up_price'] == 120
    with freeze_time(game['start'] + timedelta(minutes=10)):
        # The gathering has begun and cannot be passed, so only the fifty minutes it has left are paid for
        assert job_by_id(services.get_state(game['alice'], game['tournament'].pk), build)['speed_up_price'] == 110
        # A payer who was shown a lower price is told the new one and pays nothing
        with pytest.raises(ValidationError, match='costs 110 TNB, more than the 60 TNB you agreed to'):
            act(game, 'speed_up', job_id=build['id'], max_price=60)
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['wallet_balance'] == 1000
        assert job_by_id(state, build)['status'] == 'queued'
        with pytest.raises(ValidationError, match='max_price must be a whole number'):
            act(game, 'speed_up', job_id=build['id'], max_price='110')
        # Agreeing to more than the price still costs only the price
        state = act(game, 'speed_up', job_id=build['id'], max_price=500)
        assert state['viewer']['wallet_balance'] == 890
        assert job_by_id(state, build)['status'] == 'completed'
    assert fresh(game).system_revenue == 110


def test_moving_a_building_ahead_of_waiting_work_lowers_the_price_of_finishing_it(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 40, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']):
        first = act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])['jobs'][-1]
        craft = act(game, 'queue_job', kind='craft', item='lumber', quantity=2, plot_id=plot['id'])['jobs'][-1]
        build = act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)['jobs'][-1]
        waited = int((length(first) + length(craft)).total_seconds() // 60)
        assert build['speed_up_price'] == waited + 60
        # In front of the crafting, the farm waits for nothing but the gathering under way
        state = act(game, 'move_job', job_id=build['id'], before_job_id=craft['id'])
        assert job_by_id(state, build)['speed_up_price'] == 120
        state = act(game, 'speed_up', job_id=build['id'], max_price=120)
        assert state['viewer']['wallet_balance'] == 880
        # Either way the crafting ends up right behind the gathering
        assert job_by_id(state, craft)['start_at'] == first['end_at']


@pytest.mark.parametrize('renewable', [True, False])
def test_scarce_shared_vein_allocations_are_independent_of_polling(country_game, monkeypatch, renewable):
    from copy import deepcopy

    game = country_game
    citizen = add_citizen(game, 'second_gatherer')
    plot, tile = resource_plot(game, 'timber')
    original_layout = world.layout

    def scarce_layout(tournament, selected_plot):
        tiles, veins = original_layout(tournament, selected_plot)
        veins = {key: dict(value) for key, value in veins.items()}
        if selected_plot['id'] == plot['id']:
            veins[tile['vein_id']].update(regrowth=2, renewable=renewable)
        return tiles, veins

    monkeypatch.setattr(world, 'layout', scarce_layout)
    with freeze_time(game['start']):
        for user in (game['alice'], citizen):
            act(
                game,
                'queue_job',
                user=user,
                kind='gather',
                item='timber',
                hours=1,
                plot_id=plot['id'],
                tile_x=tile['x'],
                tile_y=tile['y'],
                destination='personal',
            )
    row = PlotState.objects.get(tournament=game['tournament'], plot_id=plot['id'])
    row.deposits[tile['vein_id']] = 10
    row.save()
    once = deepcopy(fresh(game))
    frequent = deepcopy(fresh(game))
    services._produce(once, game['start'] + timedelta(hours=1))
    for minute in range(10, 61, 10):
        services._produce(frequent, game['start'] + timedelta(minutes=minute))
    for user in (game['alice'], citizen):
        expected = 6 if renewable else 5
        assert once.state['players'][str(user.pk)]['inventory']['timber'] == expected
        assert frequent.state['players'][str(user.pk)]['inventory']['timber'] == expected


def test_proportional_deposit_reallocates_when_building_fills():
    from copy import deepcopy
    from math import inf

    consumers = [{'rate': 20 / 3600, 'room': 1, 'harvest': 0}, {'rate': 10 / 3600, 'room': inf, 'harvest': 0}]
    frequent = deepcopy(consumers)
    once_remaining = services._share_deposit(10, 100, 2 / 3600, consumers, 3600)
    remaining = 10
    for _ in range(60):
        remaining = services._share_deposit(remaining, 100, 2 / 3600, frequent, 60)
    assert consumers[0]['harvest'] == pytest.approx(1)
    assert consumers[1]['harvest'] == pytest.approx(10)
    assert once_remaining == pytest.approx(remaining)
    assert [consumer['harvest'] for consumer in consumers] == pytest.approx(
        [consumer['harvest'] for consumer in frequent]
    )


def test_finished_unplaced_weapon_stays_with_country_and_can_be_sold(country_game):
    game = country_game
    citizen = add_citizen(game, 'armory_builder')
    seed_goods(game, inventory={'lumber': 4, 'leather': 2})
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='craft', item='scorpion', quantity=1, source='tribe')
    with freeze_time(game['start'] + timedelta(minutes=20)):
        result = act(game, 'remove_member', user_id=citizen.pk)
        unit = result['units'][0]
        assert unit['tribe_id'] == 1 and unit['plot_id'] is None
        assert next(t for t in result['tribes'] if t['id'] == 1)['leader_id'] == game['alice'].pk
        with pytest.raises(PermissionDenied):
            act(game, 'deploy', user=citizen, unit_id=unit['id'], plot_id=land(game)['id'], tile_x=0, tile_y=0)
        result = act(
            game,
            'create_listing',
            kind='sell',
            item='scorpion',
            quantity=1,
            price=7,
            account='tribe',
            unit_id=unit['id'],
        )
        listing = next(offer for offer in result['listings'] if offer.get('unit_id') == unit['id'])
        assert result['units'] == []
        act(game, 'treasury_deposit', user=game['bob'], amount=20)
        target = next(p for p in result['plots'] if p['tribe_id'] == 2 and p['terrain'] == 'land')
        result = act(
            game,
            'fill_listing',
            user=game['bob'],
            listing_id=listing['id'],
            quantity=1,
            account='tribe',
            plot_id=target['id'],
            tile_x=0,
            tile_y=0,
        )
        bought = result['units'][0]
        assert bought['tribe_id'] == 2 and bought['plot_id'] == target['id']
        assert bought['target_id'] is None
        tournament = fresh(game)
        assert tournament.state['armory'] == []
        assert tournament.state['tribes'][0]['treasury'] == 7
        assert tournament.state['tribes'][1]['treasury'] == 13
        verify_accounting(tournament)


def test_food_crafting_recovers_harvesting_at_each_completed_item(country_game):
    from copy import deepcopy

    game = country_game
    citizen = add_citizen(game, 'hungry_gatherer')
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'bread': 0, 'wheat': 8})
    with freeze_time(game['start']):
        act(game, 'queue_job', user=citizen, kind='gather', item='timber', hours=1, plot_id=plot['id'])
        act(game, 'queue_job', kind='craft', item='bread', quantity=2, plot_id=land(game)['id'])
    once = deepcopy(fresh(game))
    frequent = deepcopy(fresh(game))
    services._produce(once, game['start'] + timedelta(hours=1))
    for minute in range(1, 61):
        services._produce(frequent, game['start'] + timedelta(minutes=minute))
    assert once.state['tribes'][0]['inventory']['timber'] == 9  # 3 minutes at half rate, then normal
    assert frequent.state['tribes'][0]['inventory']['timber'] == 9
    assert not once.state['tribes'][0]['hungry']
    assert not frequent.state['tribes'][0]['hungry']


def test_queue_warning_accounts_for_earlier_deliveries(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, personal={'stone': 90})
    with freeze_time(game['start']):
        first = act(
            game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'], destination='personal'
        )
        assert not first['jobs'][-1]['storage_warning']
        second = act(
            game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'], destination='personal'
        )
        assert second['jobs'][-1]['storage_warning']


def test_battle_attributes_weapons_to_elected_leader_at_settlement(country_game):
    game = country_game
    successor = add_citizen(game, 'next_leader')
    seed_goods(game, inventory={'lumber': 4, 'leather': 2})
    plot = land(game)
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='craft', item='scorpion', quantity=1)
    with freeze_time(game['start'] + timedelta(minutes=20)):
        result = services.get_state(game['alice'], game['tournament'].pk)
        unit = result['units'][0]
        assert unit['controller_id'] == game['alice'].pk
        tournament = fresh(game)
        neighbour = next(
            p for p in tournament.state['plots'] if p['id'] != plot['id'] and services.distance(plot, p) == 1
        )
        neighbour['tribe_id'] = 2
        tournament.state['tribes'][0]['elections'].append(
            {
                'id': 2,
                'opens_at': (game['start'] + timedelta(minutes=20)).isoformat(),
                'closes_at': (game['start'] + timedelta(minutes=30)).isoformat(),
                'closed': False,
                'winner_id': None,
                'votes': {str(game['alice'].pk): successor.pk, str(successor.pk): successor.pk},
            }
        )
        tournament.save(update_fields=['state'])
        act(game, 'deploy', unit_id=unit['id'], plot_id=plot['id'], tile_x=0, tile_y=0, target_id=2)
    with freeze_time(game['tournament'].ends_at):
        result = services.get_state(game['alice'], game['tournament'].pk)
        assert result['units'][0]['controller_id'] == successor.pk
        attack = result['battle']['attacks'][0]
        assert attack['controller_id'] == successor.pk
        assert attack['raw_damage'] == 12
        with pytest.raises(ValidationError, match='ended'):
            act(game, 'vote', candidate_id=game['alice'].pk)
        assert services.get_state(game['alice'], game['tournament'].pk)['battle'] == result['battle']
