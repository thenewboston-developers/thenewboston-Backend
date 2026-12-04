"""Finished work that finds its store full: the worker's pack takes what the warehouse or silo cannot, only goods
that fit in neither are lost, and each job says so once."""

from datetime import timedelta

import pytest
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import services
from thenewboston.tribes.models import Activity

from .test_country_economy import act, fresh, land, resource_plot, seed_goods


def fill(game, *, warehouse=0, silo=0, pack=0):
    """Leave exactly this many free spaces in each of alice's stores, taking the rest up with goods she will not use."""
    state = services.get_state(game['alice'], game['tournament'].pk)
    country = next(tribe for tribe in state['tribes'] if tribe['id'] == 1)['storage']
    seed_goods(
        game,
        inventory={
            'coal': country['materials']['capacity'] - country['materials']['used'] - warehouse,
            'fish': country['food']['capacity'] - country['food']['used'] - silo,
        },
        personal={'coal': state['viewer']['storage']['capacity'] - state['viewer']['storage']['used'] - pack},
    )


def gather(game, item='timber', destination='tribe', hours=1):
    plot, _ = resource_plot(game, item)
    return act(game, 'queue_job', kind='gather', item=item, hours=hours, plot_id=plot['id'], destination=destination)


def stores(game):
    state = services.get_state(game['alice'], game['tournament'].pk)
    return next(tribe for tribe in state['tribes'] if tribe['id'] == 1)['inventory'], state['viewer']['inventory']


def reports(game):
    """What the activity log says about goods that did not land where they were sent."""
    entries = Activity.objects.filter(tournament=game['tournament'], user=game['alice']).order_by('id')
    return [entry.text for entry in entries if ' was full.' in entry.text or ' were full.' in entry.text]


def test_a_full_warehouse_sends_gathered_goods_to_the_workers_pack(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game, pack=50)
        queued = gather(game)['jobs'][-1]
        # The warehouse is expected to overflow, but nothing is at risk while the pack has room for it
        assert queued['storage_warning'] and not queued['storage_loss']
    # Reading the state every few minutes delivers the goods a little at a time
    for minutes in range(5, 65, 5):
        with freeze_time(game['start'] + timedelta(minutes=minutes)):
            country, pack = stores(game)
    assert country.get('timber', 0) == 0
    assert pack['timber'] == 10
    job = services.get_state(game['alice'], game['tournament'].pk)['jobs'][-1]
    assert (job['status'], job['completed'], job['output_to_pack']) == ('completed', 10, 10)
    assert 'output_lost' not in job
    assert reports(game) == ['Put 10 gathered timber in their pack: the warehouse was full.']


def test_goods_are_lost_only_when_the_pack_is_full_as_well(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game, warehouse=3, pack=4)
        queued = gather(game)['jobs'][-1]
        assert queued['storage_warning'] and queued['storage_loss']
    with freeze_time(game['start'] + timedelta(hours=1)):
        country, pack = stores(game)
    assert (country['timber'], pack['timber']) == (3, 4)
    job = services.get_state(game['alice'], game['tournament'].pk)['jobs'][-1]
    assert (job['completed'], job['output_to_pack'], job['output_lost']) == (10, 4, 3)
    assert reports(game) == [
        'Put 4 gathered timber in their pack and lost 3: the warehouse and then their pack were full.'
    ]


def test_goods_that_fit_nowhere_are_reported_once_as_lost(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game)
        gather(game)
    for minutes in range(10, 70, 10):
        with freeze_time(game['start'] + timedelta(minutes=minutes)):
            country, pack = stores(game)
    assert country.get('timber', 0) == pack.get('timber', 0) == 0
    assert reports(game) == ['Lost 10 gathered timber: the warehouse and their pack were full.']


def test_food_overflows_from_the_silo_and_ignores_room_in_the_warehouse(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game, warehouse=500, pack=50)
        gather(game, item='wheat')
    with freeze_time(game['start'] + timedelta(hours=1)):
        country, pack = stores(game)
    assert country.get('wheat', 0) == 0
    assert pack['wheat'] == 10
    assert reports(game) == ['Put 10 gathered wheat in their pack: the silo was full.']


def test_a_full_pack_does_not_send_goods_to_the_country(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game, warehouse=500)
        queued = gather(game, destination='personal')['jobs'][-1]
        assert queued['storage_warning'] and queued['storage_loss']
    with freeze_time(game['start'] + timedelta(hours=1)):
        country, pack = stores(game)
    assert country.get('timber', 0) == pack.get('timber', 0) == 0
    job = services.get_state(game['alice'], game['tournament'].pk)['jobs'][-1]
    assert (job.get('output_to_pack', 0), job['output_lost']) == (0, 10)
    assert reports(game) == ['Lost 10 gathered timber: their pack was full.']


def test_crafted_goods_overflow_into_the_pack_with_one_report_for_the_whole_job(country_game):
    game = country_game
    with freeze_time(game['start']):
        seed_goods(game, personal={'timber': 20})
        fill(game, pack=0)
        queued = act(
            game,
            'queue_job',
            kind='craft',
            item='lumber',
            quantity=10,
            plot_id=land(game)['id'],
            source='personal',
            destination='tribe',
        )['jobs'][-1]
        # Each lumber takes the place of the two timber it was made from, so the full pack still has room for it
        assert queued['storage_warning'] and not queued['storage_loss']
    # Every lumber is finished, and delivered, on its own
    for minutes in range(2, 22, 2):
        with freeze_time(game['start'] + timedelta(minutes=minutes)):
            country, pack = stores(game)
    assert country.get('lumber', 0) == 0
    assert (pack['lumber'], pack['timber']) == (10, 0)
    assert reports(game) == ['Put 10 crafted lumber in their pack: the warehouse was full.']


def test_cancelled_work_reports_what_it_had_already_put_elsewhere(country_game):
    game = country_game
    with freeze_time(game['start']):
        fill(game, pack=50)
        job = gather(game, hours=2)['jobs'][-1]
    with freeze_time(game['start'] + timedelta(hours=1)):
        act(game, 'cancel_job', job_id=job['id'])
        _, pack = stores(game)
    assert pack['timber'] == 10
    assert reports(game) == ['Put 10 gathered timber in their pack: the warehouse was full.']


def test_work_with_room_reports_nothing(country_game):
    game = country_game
    with freeze_time(game['start']):
        queued = gather(game)['jobs'][-1]
        assert not queued['storage_warning'] and not queued['storage_loss']
    with freeze_time(game['start'] + timedelta(hours=1)):
        country, pack = stores(game)
    assert country['timber'] == 10
    # A pack that took nothing is left as it was, and the job carries no counts
    assert 'timber' not in pack
    job = services.get_state(game['alice'], game['tournament'].pk)['jobs'][-1]
    assert 'output_to_pack' not in job and 'output_lost' not in job
    assert reports(game) == []


def test_moving_goods_by_hand_into_a_full_store_is_still_refused(country_game):
    game = country_game
    with freeze_time(game['start']):
        seed_goods(game, personal={'timber': 5})
        fill(game, pack=50)
        with pytest.raises(ValidationError, match='room'):
            act(game, 'transfer_items', item='timber', quantity=1, source='personal', destination='tribe')
        _, pack = stores(game)
    assert pack['timber'] == 5
    assert fresh(game).state['tribes'][0]['inventory'].get('timber', 0) == 0
