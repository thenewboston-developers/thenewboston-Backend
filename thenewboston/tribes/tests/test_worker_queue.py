"""The worker's queue: what a job is bound for, reordering work that has not started, and closing gaps."""

from datetime import timedelta

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes.models import Activity

from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def home_plot(game):
    tournament = game['tournament']
    tournament.refresh_from_db()
    return next(p for p in tournament.state['plots'] if p['tribe_id'] == game['alice_tribe'])


def stock_warehouse(game, **goods):
    tournament = game['tournament']
    tournament.refresh_from_db()
    tribe = next(t for t in tournament.state['tribes'] if t['id'] == game['alice_tribe'])
    tribe['inventory'].update(goods)
    tournament.save(update_fields=['state'])


def book_other_workers(game, plot_id, start, end, workers=5):
    """Fill a deposit with other players' gathering for a stretch of time."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    state = tournament.state
    for user in baker.make('users.User', _quantity=workers):
        state['players'][str(user.pk)] = {
            'id': user.pk,
            'username': user.username,
            'inventory': {},
            'production': {},
            'experience': {},
        }
        state['jobs'].append(
            {
                'id': state['next_id'],
                'user_id': user.pk,
                'tribe_id': game['alice_tribe'],
                'kind': 'gather',
                'item': 'wheat',
                'quantity': 40,
                'completed': 0,
                'plot_id': plot_id,
                'start_at': start.isoformat(),
                'end_at': end.isoformat(),
                'status': 'queued',
                'source': 'tribe',
                'destination': 'tribe',
                'inputs': {},
                'target_id': None,
            }
        )
        state['next_id'] += 1
    tournament.save(update_fields=['state'])


def queue_of(game, state):
    """Alice's unfinished jobs in running order, as (id, minutes from the first start, minutes long, status)."""
    alice = game['alice_wallet'].owner_id
    jobs = sorted(
        (j for j in state['jobs'] if j['user_id'] == alice and j['status'] in ('working', 'queued')),
        key=lambda j: parse_datetime(j['start_at']),
    )
    if not jobs:
        return []
    origin = parse_datetime(jobs[0]['start_at'])
    return [
        (
            j['id'],
            round((parse_datetime(j['start_at']) - origin).total_seconds() / 60),
            round((parse_datetime(j['end_at']) - parse_datetime(j['start_at'])).total_seconds() / 60),
            j['status'],
        )
        for j in jobs
    ]


def queue_three(game, now):
    """A one-hour gather that starts at once, then twenty minutes of lumber, then a two-hour gather."""
    tournament, plot = game['tournament'], home_plot(game)
    stock_warehouse(game, timber=100, stone=100)
    with freeze_time(now):
        first = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1)['jobs'][-1]
        action(game['alice'], tournament, 'queue', kind='craft', item='lumber', quantity=10, plot_id=plot['id'])
        state = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=2)
    ids = [row[0] for row in queue_of(game, state)]
    assert ids[0] == first['id']
    return ids, state


def test_buildings_and_military_are_bound_for_their_plot_and_not_for_a_pack_or_warehouse(active_game):
    game = active_game
    tournament, plot = game['tournament'], home_plot(game)
    stock_warehouse(game, timber=100, stone=100, lumber=20)
    by_item = {}
    for fields in (
        {'kind': 'build', 'item': 'workshop', 'destination': 'personal'},
        {'kind': 'craft', 'item': 'barricade', 'quantity': 1, 'destination': 'personal'},
        {'kind': 'craft', 'item': 'lumber', 'quantity': 1, 'destination': 'personal'},
        {'kind': 'gather', 'hours': 1},
    ):
        state = action(game['alice'], tournament, 'queue', plot_id=plot['id'], **fields)
    by_item = {job['item']: job for job in state['jobs']}
    assert by_item['workshop']['destination'] is None
    assert by_item['barricade']['destination'] is None
    assert by_item['lumber']['destination'] == 'personal'
    assert by_item['wheat']['destination'] == 'tribe'
    assert by_item['workshop']['plot_id'] == plot['id']
    # A building queued before the place was dropped still reads as bound for its plot
    tournament.refresh_from_db()
    stored = next(j for j in tournament.state['jobs'] if j['item'] == 'workshop')
    stored['destination'] = 'tribe'
    tournament.save(update_fields=['state'])
    state = snapshot(game['alice'], tournament)
    assert next(j for j in state['jobs'] if j['item'] == 'workshop')['destination'] is None


def test_unstarted_work_can_be_put_in_a_new_order_and_runs_back_to_back(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    (first, lumber, gather), state = queue_three(game, now)
    assert queue_of(game, state) == [(first, 0, 60, 'working'), (lumber, 60, 20, 'queued'), (gather, 80, 120, 'queued')]
    records = Activity.objects.filter(tournament=tournament).count()
    with freeze_time(now + timedelta(minutes=10)):
        state = action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=lumber)
        assert queue_of(game, state) == [
            (first, 0, 60, 'working'),
            (gather, 60, 120, 'queued'),
            (lumber, 180, 20, 'queued'),
        ]
        # Without a job to go in front of, the job goes last
        state = action(game['alice'], tournament, 'move_job', job_id=gather)
        assert queue_of(game, state) == [
            (first, 0, 60, 'working'),
            (lumber, 60, 20, 'queued'),
            (gather, 80, 120, 'queued'),
        ]
        state = action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=lumber)
    # Reordering changes no goods, so the tribe's record stays quiet
    assert Activity.objects.filter(tournament=tournament).count() == records
    # The moved gathering produces during its new hours, and the lumber after it
    with freeze_time(now + timedelta(hours=2)):
        state = snapshot(game['alice'], tournament)
        tribe = next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])
        assert tribe['inventory']['wheat'] == 10 + 10
        assert tribe['inventory'].get('lumber', 0) == 0
    with freeze_time(now + timedelta(hours=3, minutes=20, seconds=1)):
        state = snapshot(game['alice'], tournament)
        tribe = next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])
        assert tribe['inventory']['wheat'] == 10 + 20
        assert tribe['inventory']['lumber'] == 10
        assert queue_of(game, state) == []


def test_only_the_workers_own_unstarted_jobs_can_be_moved(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    (first, lumber, gather), state = queue_three(game, now)
    before = queue_of(game, state)
    with freeze_time(now + timedelta(minutes=10)):
        # Work under way stays where it is, and nothing can be put in front of it
        action(game['alice'], tournament, 'move_job', job_id=first, expected=400)
        action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=first, expected=400)
        action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=gather, expected=400)
        action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=10**6, expected=404)
        action(game['alice'], tournament, 'move_job', job_id='x', expected=400)
        action(game['alice'], tournament, 'move_job', expected=400)
        # Another player's worker
        response = game['bob'].post(
            '/api/tribes/actions',
            {
                'tournament_id': tournament.pk,
                'request_id': '4f8a3c1e-9a52-4f3e-8a55-0d2b7e0a8f11',
                'action': 'move_job',
                'job_id': gather,
            },
            format='json',
        )
        assert response.status_code == 403
        assert response.data['code'] == 'tribes_action_forbidden'
        assert queue_of(game, snapshot(game['alice'], tournament)) == before
        action(game['alice'], tournament, 'cancel_job', job_id=lumber)
        action(game['alice'], tournament, 'move_job', job_id=lumber, expected=400)


def test_cancelling_moves_the_rest_of_the_queue_up(active_game):
    game = active_game
    tournament = game['tournament']
    now = timezone.now()
    (first, lumber, gather), _ = queue_three(game, now)
    with freeze_time(now + timedelta(minutes=30)):
        state = action(game['alice'], tournament, 'cancel_job', job_id=lumber)
        assert queue_of(game, state) == [(first, 0, 60, 'working'), (gather, 60, 120, 'queued')]
        # Cancelling the work under way starts the next job at once
        state = action(game['alice'], tournament, 'cancel_job', job_id=first)
        assert queue_of(game, state) == [(gather, 0, 120, 'working')]
        started = parse_datetime(next(j for j in state['jobs'] if j['id'] == gather)['start_at'])
        assert started == now + timedelta(minutes=30)
    with freeze_time(now + timedelta(hours=2, minutes=30, seconds=1)):
        state = snapshot(game['alice'], tournament)
        tribe = next(t for t in state['tribes'] if t['id'] == game['alice_tribe'])
        # Half an hour of the cancelled gathering, then all of the one that moved up
        assert tribe['inventory']['wheat'] == 5 + 20
        assert tribe['inventory']['timber'] == 100


def test_a_full_deposit_refuses_a_move_and_keeps_times_on_cancel(active_game):
    game = active_game
    tournament, plot = game['tournament'], home_plot(game)
    now = timezone.now()
    (first, lumber, gather), state = queue_three(game, now)
    untouched = queue_of(game, state)
    # Five other workers hold the deposit from the end of the first job until the second gathering was due
    book_other_workers(game, plot['id'], now + timedelta(minutes=60), now + timedelta(minutes=80))
    with freeze_time(now + timedelta(minutes=10)):
        action(game['alice'], tournament, 'move_job', job_id=gather, before_job_id=lumber, expected=400)
        assert queue_of(game, snapshot(game['alice'], tournament)) == untouched
        # Cancelling the lumber would pull the gathering into those twenty minutes, so it stays put instead
        state = action(game['alice'], tournament, 'cancel_job', job_id=lumber)
        assert queue_of(game, state) == [(first, 0, 60, 'working'), (gather, 80, 120, 'queued')]


def test_a_sixth_worker_cannot_be_booked_on_a_full_deposit(active_game):
    game = active_game
    tournament, plot = game['tournament'], home_plot(game)
    now = timezone.now()
    book_other_workers(game, plot['id'], now + timedelta(minutes=30), now + timedelta(minutes=90), workers=4)
    with freeze_time(now):
        state = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1)
        own_job = next(job for job in state['jobs'] if job['user_id'] == game['alice_wallet'].owner_id)
        action(game['alice'], tournament, 'cancel_job', job_id=own_job['id'])
    book_other_workers(game, plot['id'], now + timedelta(minutes=59), now + timedelta(minutes=120), workers=1)
    with freeze_time(now):
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1, expected=400)
        # Work that does not use the deposit is unaffected, and gathering fits again once a place frees up
        stock_warehouse(game, timber=20)
        action(game['alice'], tournament, 'queue', kind='craft', item='lumber', quantity=10, plot_id=plot['id'])
    with freeze_time(now + timedelta(minutes=10)):
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1, expected=400)
    with freeze_time(now + timedelta(minutes=95)):
        action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1)
