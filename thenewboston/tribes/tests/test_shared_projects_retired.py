"""Tribes no longer have shared projects: nothing offers them, and the tournaments that had them lose no goods."""

from datetime import timedelta

import pytest
from django.db import connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from thenewboston.tribes.rules import catalog

from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [('tribes', '0003_tournament_cover_image')]
RETIRED = [('tribes', '0004_retire_shared_projects')]


def test_the_game_no_longer_knows_shared_projects(active_game):
    game = active_game
    alice, tournament = game['alice'], game['tournament']

    state = snapshot(alice, tournament)
    assert 'work_orders' not in state
    assert 'work_order_items' not in state['catalog']
    assert 'work_order_items' not in catalog()
    tournament.refresh_from_db()
    assert 'work_orders' not in tournament.state

    project = {'title': 'Build tools', 'item': 'timber', 'quantity': 10}
    for name, fields in (
        ('create_work_order', project),
        ('contribute_work_order', {'work_order_id': 1, 'quantity': 1}),
        ('cancel_work_order', {'work_order_id': 1}),
    ):
        refused = action(alice, tournament, name, expected=400, **fields)
        assert refused[0]['message'] == 'Unknown country game action.'


@pytest.fixture
def before_retirement(transactional_db):
    executor = MigrationExecutor(connection)
    # The empty test database has no activity to recover; production cleanup stays irreversible.
    cleanup = executor.loader.get_migration('tribes', '0007_clear_restarted_playtest_activity').operations[0]
    reverse_code = cleanup.reverse_code
    cleanup.reverse_code = migrations.RunPython.noop
    try:
        executor.migrate(BEFORE)
    finally:
        cleanup.reverse_code = reverse_code
    try:
        yield executor.loader.project_state(BEFORE).apps
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


def order(order_id, **values):
    return {
        'id': order_id,
        'tribe_id': 1,
        'title': f'Project {order_id}',
        'description': '',
        'item': 'timber',
        'quantity': 10,
        'contributed': 0,
        'status': 'open',
        **values,
    }


def tournament_with(apps, *, status, orders):
    now = timezone.now()
    return apps.get_model('tribes', 'Tournament').objects.create(
        title=f'A tournament that is {status}',
        max_players=8,
        status=status,
        starts_at=now - timedelta(days=2),
        ends_at=now + timedelta(days=5) if status == 'active' else now - timedelta(days=1),
        state={
            'next_id': 50,
            'tribes': [
                {'id': 1, 'name': 'Iron Wolves', 'inventory': {'timber': 3, 'stone': 7}, 'treasury': 0},
                {'id': 2, 'name': 'Golden Legion', 'inventory': {}, 'treasury': 0},
            ],
            'work_orders': orders,
        },
    )


def retire():
    executor = MigrationExecutor(connection)
    executor.migrate(RETIRED)
    return executor.loader.project_state(RETIRED).apps


def record(apps, tournament, tribe_id):
    rows = apps.get_model('tribes', 'Activity').objects.filter(tournament_id=tournament.pk, tribe_id=tribe_id)
    return list(rows.order_by('pk').values_list('text', 'user_id'))


def test_retiring_shared_projects_hands_held_goods_back_to_the_warehouse(before_retirement):
    playing = tournament_with(
        before_retirement,
        status='active',
        orders=[
            order(11, title='Build tools', contributed=4),
            order(12, title='Fill the shed', item='iron_ore', contributed=6, quantity=6, status='completed'),
            order(13, title='Dropped', contributed=5, status='cancelled'),
            # Counted from what the tribe made, so the two catapults are on the map and nothing is held
            order(14, title='Two catapults', item='catapult', quantity=3, contributed=2),
            order(15, title='Their stone', item='stone_block', contributed=9, tribe_id=2),
            order(16, title='Nothing yet'),
        ],
    )
    finished = tournament_with(before_retirement, status='finished', orders=[order(21, contributed=4)])
    untouched = before_retirement.get_model('tribes', 'Tournament').objects.create(
        title='Never had the list',
        max_players=8,
        starts_at=timezone.now(),
        ends_at=timezone.now() + timedelta(days=7),
        state={'next_id': 1, 'tribes': []},
    )

    apps = retire()

    Tournament = apps.get_model('tribes', 'Tournament')
    state = Tournament.objects.get(pk=playing.pk).state
    assert 'work_orders' not in state
    assert state['next_id'] == 50
    wolves, legion = state['tribes']
    assert wolves['inventory'] == {'timber': 7, 'stone': 7}
    assert legion['inventory'] == {'stone_block': 9}
    assert record(apps, playing, 1) == [
        ('Shared projects were retired. “Build tools” was closed and its 4 timber went back to the warehouse.', None),
        ('Shared projects were retired. “Two catapults” was closed.', None),
        ('Shared projects were retired. “Nothing yet” was closed.', None),
    ]
    assert record(apps, playing, 2) == [
        (
            'Shared projects were retired. “Their stone” was closed and its 9 stone block went back to the warehouse.',
            None,
        ),
    ]

    # A finished tournament is history: the list goes, its goods and its record stay as they were
    state = Tournament.objects.get(pk=finished.pk).state
    assert 'work_orders' not in state
    assert state['tribes'][0]['inventory'] == {'timber': 3, 'stone': 7}
    assert record(apps, finished, 1) == []
    assert Tournament.objects.get(pk=untouched.pk).state == {'next_id': 1, 'tribes': []}

    # Running it again finds nothing left to hand back
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    assert Tournament.objects.get(pk=playing.pk).state['work_orders'] == []
    retire()
    assert Tournament.objects.get(pk=playing.pk).state['tribes'][0]['inventory'] == {'timber': 7, 'stone': 7}
    assert len(record(apps, playing, 1)) == 3
