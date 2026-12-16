from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, transaction
from django.test import RequestFactory
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from model_bakery import baker
from rest_framework.exceptions import PermissionDenied, ValidationError

from thenewboston.product_analytics.context import current_request
from thenewboston.product_analytics.models import AnalyticsEvent, GameAnalyticsContext
from thenewboston.product_analytics.tribes import queue_key, record_completed_work, rejection_reason
from thenewboston.tribes.models import ActionReceipt
from thenewboston.tribes.rules import distance
from thenewboston.tribes.services import add_participant, advance_tournament, assign_participant, perform_action

from .test_country_economy import act, fresh, land, resource_plot, seed_goods
from .test_integrity import action, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def analytics_enabled(settings):
    settings.POSTHOG_ENABLED = True


@contextmanager
def actor_request(user):
    request = RequestFactory().post('/admin/tribes/', HTTP_X_POSTHOG_SESSION_ID=str(uuid4()))
    request.user = user
    token = current_request.set(request)
    try:
        yield
    finally:
        current_request.reset(token)


def track(client, *, opt_out=False, internal=False):
    session_id = str(uuid4())
    client.credentials(
        HTTP_X_POSTHOG_SESSION_ID=session_id,
        HTTP_X_POSTHOG_OPT_OUT='1' if opt_out else '0',
        HTTP_X_POSTHOG_INTERNAL_TRAFFIC='1' if internal else '0',
    )
    return session_id


def queue_work(game, *, request_id=None):
    tournament = game['tournament']
    tournament.refresh_from_db()
    plot = next(plot for plot in tournament.state['plots'] if plot['tribe_id'] == game['alice_tribe'])
    return action(
        game['alice'],
        tournament,
        'queue_job',
        kind='gather',
        item='wheat',
        plot_id=plot['id'],
        hours=1,
        request_id=request_id,
    )


def test_successful_receipts_and_first_production_are_once_and_exclude_message_text(active_game):
    game = active_game
    session_id = track(game['alice'])
    secret = 'A private message that must never enter analytics'
    action(game['alice'], game['tournament'], 'message', text=secret)
    assert not AnalyticsEvent.objects.filter(event='tribes_first_productive_action').exists()
    request_id = uuid4()
    queue_work(game, request_id=request_id)
    queue_work(game, request_id=request_id)
    queue_work(game)
    assert AnalyticsEvent.objects.filter(event='tribes_action_succeeded').count() == 3
    assert AnalyticsEvent.objects.filter(event='tribes_work_queued').count() == 2
    first = AnalyticsEvent.objects.get(event='tribes_first_productive_action')
    assert first.properties['action'] == 'queue_job'
    assert first.properties['activity_type'] == 'player'
    assert first.properties['$session_id'] == session_id
    assert first.distinct_id == str(game['alice_wallet'].owner_id)
    assert secret not in str(list(AnalyticsEvent.objects.values('properties')))


def test_completed_jobs_and_idle_queue_are_background_and_do_not_borrow_spectator_identity(active_game):
    game = active_game
    track(game['alice'], internal=True)
    queue_work(game)
    state = queue_work(game)
    track(game['bob'])
    end = max(parse_datetime(job['end_at']) for job in state['jobs'])
    with freeze_time(end + timedelta(seconds=1)):
        snapshot(game['bob'], game['tournament'])
        snapshot(game['alice'], game['tournament'])
        advance_tournament(game['tournament'].pk)
    completed = AnalyticsEvent.objects.filter(event='tribes_work_completed')
    assert completed.count() == 2
    for event in completed:
        assert event.properties['tournament_id'] == game['tournament'].pk
        assert event.properties['work_kind'] == 'gather'
        assert event.properties['completion_outcome'] == 'finished'
        assert event.properties['item'] == 'wheat'
        assert event.properties['quantity_produced'] == 10
        assert event.properties['planned_duration_seconds'] == 3600
        assert event.properties['actual_duration_seconds'] == 3600
    assert AnalyticsEvent.objects.filter(event='tribes_queue_idle').count() == 1
    for event in list(completed) + list(AnalyticsEvent.objects.filter(event='tribes_queue_idle')):
        assert event.distinct_id == str(game['alice_wallet'].owner_id)
        assert event.properties['activity_type'] == 'background'
        assert event.properties['internal_traffic']
        assert '$session_id' not in event.properties
        assert event.occurred_at <= end


def test_queue_is_not_idle_until_final_assignment_finishes(active_game):
    game = active_game
    track(game['alice'])
    queue_work(game)
    state = queue_work(game)
    first, second = sorted(state['jobs'], key=lambda job: job['end_at'])
    with freeze_time(parse_datetime(first['end_at']) + timedelta(seconds=1)):
        advance_tournament(game['tournament'].pk)
    assert AnalyticsEvent.objects.filter(event='tribes_work_completed').count() == 1
    assert not AnalyticsEvent.objects.filter(event='tribes_queue_idle').exists()
    with freeze_time(parse_datetime(second['end_at']) + timedelta(seconds=1)):
        advance_tournament(game['tournament'].pk)
    assert AnalyticsEvent.objects.filter(event='tribes_queue_idle').count() == 1


@pytest.mark.parametrize('opt_out_on_completion_request', [False, True])
def test_opt_out_prevents_background_completion_even_during_the_opt_out_request(
    active_game, opt_out_on_completion_request
):
    game = active_game
    track(game['alice'])
    state = queue_work(game)
    job = state['jobs'][-1]
    track(game['alice'], opt_out=True)
    if not opt_out_on_completion_request:
        snapshot(game['alice'], game['tournament'])
    with freeze_time(parse_datetime(job['end_at']) + timedelta(seconds=1)):
        if opt_out_on_completion_request:
            snapshot(game['alice'], game['tournament'])
        else:
            advance_tournament(game['tournament'].pk)
    assert not AnalyticsEvent.objects.filter(event__in=['tribes_work_completed', 'tribes_queue_idle']).exists()
    assert not GameAnalyticsContext.objects.get(key=queue_key(game['tournament'].pk, job['id'])).enabled


def test_old_work_without_identity_is_not_attributed_to_person_who_polls(active_game):
    game = active_game
    track(game['alice'])
    state = queue_work(game)
    job = state['jobs'][-1]
    GameAnalyticsContext.objects.filter(key=queue_key(game['tournament'].pk, job['id'])).delete()
    track(game['bob'])
    with freeze_time(parse_datetime(job['end_at']) + timedelta(seconds=1)):
        snapshot(game['bob'], game['tournament'])
    assert not AnalyticsEvent.objects.filter(event__in=['tribes_work_completed', 'tribes_queue_idle']).exists()


def test_cancelled_final_assignment_has_idle_state_but_not_a_completed_job(active_game):
    game = active_game
    track(game['alice'])
    state = queue_work(game)
    action(game['alice'], game['tournament'], 'cancel_job', job_id=state['jobs'][-1]['id'])
    idle = AnalyticsEvent.objects.get(event='tribes_queue_idle')
    assert idle.properties['reason'] == 'cancelled'
    assert idle.properties['activity_type'] == 'background'
    assert '$session_id' not in idle.properties
    assert not AnalyticsEvent.objects.filter(event='tribes_work_completed').exists()


def test_each_job_of_a_bulk_order_is_recorded_and_calling_them_off_leaves_the_queue_idle(active_game):
    game = active_game
    tournament = game['tournament']
    tournament.refresh_from_db()
    tribe = next(tribe for tribe in tournament.state['tribes'] if tribe['id'] == game['alice_tribe'])
    tribe['inventory']['lumber'] = 15
    tribe['known_recipes'] = ['barricade']
    tournament.save(update_fields=['state'])
    taken = {row.plot_id for row in tournament.plot_states.all() if row.buildings}
    plot = next(
        plot
        for plot in tournament.state['plots']
        if plot['tribe_id'] == tribe['id'] and plot['terrain'] == 'land' and plot['id'] not in taken
    )
    track(game['alice'])
    tiles = [{'tile_x': x, 'tile_y': 0} for x in range(3)]
    state = action(game['alice'], tournament, 'queue_builds', item='barricade', plot_id=plot['id'], tiles=tiles)
    ids = [job['id'] for job in state['jobs']]
    queued = AnalyticsEvent.objects.filter(event='tribes_work_queued')
    assert sorted(event.properties['job_id'] for event in queued) == sorted(ids) and len(ids) == 3
    assert {(event.properties['action'], event.properties['work_kind']) for event in queued} == {
        ('queue_builds', 'build')
    }
    assert AnalyticsEvent.objects.filter(event='tribes_action_succeeded').count() == 1
    action(game['alice'], tournament, 'cancel_builds', job_ids=ids)
    assert AnalyticsEvent.objects.get(event='tribes_queue_idle').properties['reason'] == 'cancelled'


def test_rejections_have_fixed_categories_and_retry_can_later_succeed(active_game):
    game = active_game
    track(game['alice'])
    request_id = uuid4()
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=1001, request_id=request_id, expected=400)
    failed = AnalyticsEvent.objects.get(event='tribes_action_failed')
    assert failed.properties['reason'] == 'insufficient_resources'
    assert failed.properties['action'] == 'treasury_deposit'
    assert not ActionReceipt.objects.filter(request_id=request_id).exists()
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=1, request_id=request_id)
    assert AnalyticsEvent.objects.filter(event='tribes_action_succeeded').count() == 1
    assert AnalyticsEvent.objects.filter(event='tribes_action_failed').count() == 1
    secret = 'PRIVATE arbitrary input'
    action(game['alice'], game['tournament'], secret, password=secret, expected=400)
    failure = AnalyticsEvent.objects.filter(event='tribes_action_failed').latest('occurred_at')
    assert failure.properties['action'] == 'unknown'
    assert failure.properties['reason'] == 'unknown_action'
    assert secret not in str(failure.properties)


@pytest.mark.parametrize(
    ('message', 'reason'),
    [
        ('This tournament has ended.', 'tournament_finished'),
        ('Production, trading and treasury access open at kickoff.', 'tournament_not_started'),
        ('Work must finish before the tournament ends and within a 24-hour queue.', 'queue_full'),
        ('Reordered work must finish within 24 hours and before tournament end.', 'queue_full'),
        ('Claim must finish within your queue and before the tournament ends.', 'queue_full'),
        ('This work is already complete or cancelled.', 'assignment_inactive'),
        ('This building work is already finished.', 'assignment_inactive'),
        ('Your country needs a finished furnace.', 'facility_required'),
        ('Your country needs a finished workshop.', 'facility_required'),
        ('The leader must wait for a successor before leaving.', 'leader_must_wait'),
        ('Your country needs a finished PRIVATE arbitrary input.', 'invalid_request'),
    ],
)
def test_current_rejection_wording_maps_to_bounded_categories(message, reason):
    assert rejection_reason(ValidationError(message)) == reason


@pytest.mark.parametrize('message', ['Join a country before starting work or trades.', 'Join a country before voting.'])
def test_country_membership_rejections_keep_their_category_for_both_error_types(message):
    assert rejection_reason(PermissionDenied(message)) == 'tribe_not_assigned'
    assert rejection_reason(ValidationError(message)) == 'tribe_not_assigned'


def test_pre_kickoff_action_records_current_tournament_not_started_category(tribes_game):
    game = tribes_game
    track(game['alice'])
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=1, expected=400)
    event = AnalyticsEvent.objects.get(event='tribes_action_failed')
    assert event.properties['reason'] == 'tournament_not_started'
    assert event.properties['action'] == 'treasury_deposit'
    assert 'kickoff' not in str(event.properties)


def test_missing_facility_action_records_only_the_fixed_requirement_category(active_game):
    game = active_game
    track(game['alice'])
    plot = next(plot for plot in game['tournament'].state['plots'] if plot['tribe_id'] == game['alice_tribe'])
    action(game['alice'], game['tournament'], 'queue_job', kind='craft', item='axe', plot_id=plot['id'], expected=400)
    event = AnalyticsEvent.objects.get(event='tribes_action_failed')
    assert event.properties['reason'] == 'facility_required'
    assert event.properties['action'] == 'queue_job'
    assert 'workshop' not in str(event.properties)


def test_polling_never_records_player_activity(active_game):
    game = active_game
    track(game['alice'])
    snapshot(game['alice'], game['tournament'])
    snapshot(game['alice'], game['tournament'])
    assert not AnalyticsEvent.objects.exists()


def test_land_purchase_distinguishes_adjacency_from_insufficient_treasury(active_game):
    game = active_game
    track(game['alice'])
    tournament = game['tournament']
    tournament.refresh_from_db()
    homes = [plot for plot in tournament.state['plots'] if plot['tribe_id'] == game['alice_tribe']]
    for adjacent, reason in ((False, 'non_adjacent_land'), (True, 'insufficient_resources')):
        plot = next(
            plot
            for plot in tournament.state['plots']
            if plot['tribe_id'] is None and any(distance(home, plot) == 1 for home in homes) == adjacent
        )
        action(game['alice'], tournament, 'purchase_land', plot_id=plot['id'], expected=400)
        event = AnalyticsEvent.objects.filter(event='tribes_action_failed').latest('occurred_at')
        assert event.properties['action'] == 'purchase_land'
        assert event.properties['reason'] == reason
    assert not AnalyticsEvent.objects.filter(event='tribes_action_succeeded').exists()
    assert not ActionReceipt.objects.filter(tournament=tournament).exists()


def test_settlement_records_queue_and_completion_with_the_players_identity(active_game):
    game = active_game
    track(game['alice'])
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=200)
    game['tournament'].refresh_from_db()
    country = next(t for t in game['tournament'].state['tribes'] if t['id'] == game['alice_tribe'])
    country['inventory'].update(lumber=20, stone=20, bread=10)
    game['tournament'].save(update_fields=['state'])
    homes = [p for p in game['tournament'].state['plots'] if p['tribe_id'] == country['id']]
    target = next(
        p
        for p in game['tournament'].state['plots']
        if p['tribe_id'] is None and any(distance(p, h) == 1 for h in homes)
    )
    state = action(game['alice'], game['tournament'], 'purchase_land', plot_id=target['id'])
    job = next(row for row in state['jobs'] if row['kind'] == 'settle')
    queued = AnalyticsEvent.objects.get(event='tribes_work_queued')
    assert queued.properties['work_kind'] == 'settle'
    with freeze_time(parse_datetime(job['end_at'])):
        snapshot(game['alice'], game['tournament'])
    completed = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert completed.properties['work_kind'] == 'settle'
    assert completed.properties['job_id'] == queued.properties['job_id'] == job['id']


def test_opted_out_first_action_does_not_become_a_later_first_action(active_game):
    game = active_game
    track(game['alice'], opt_out=True)
    queue_work(game)
    assert not AnalyticsEvent.objects.exists()
    track(game['alice'])
    queue_work(game)
    assert AnalyticsEvent.objects.filter(event='tribes_action_succeeded').count() == 1
    assert not AnalyticsEvent.objects.filter(event='tribes_first_productive_action').exists()


def test_retired_transfer_receipt_still_establishes_historical_activation(active_game):
    game = active_game
    baker.make(
        ActionReceipt,
        tournament=game['tournament'],
        actor=game['alice_wallet'].owner,
        request_id=uuid4(),
        action='transfer_tnb',
    )
    track(game['alice'])
    queue_work(game)
    assert AnalyticsEvent.objects.filter(event='tribes_action_succeeded').count() == 1
    assert not AnalyticsEvent.objects.filter(event='tribes_first_productive_action').exists()


def test_retired_transfer_is_only_recorded_as_an_unknown_rejected_action(active_game):
    game = active_game
    track(game['alice'])
    action(
        game['alice'],
        game['tournament'],
        'transfer_tnb',
        amount=5,
        recipient_tribe_id=game['bob_tribe'],
        expected=400,
    )
    event = AnalyticsEvent.objects.get(event='tribes_action_failed')
    assert event.properties['action'] == 'unknown'
    assert event.properties['reason'] == 'unknown_action'
    assert not AnalyticsEvent.objects.filter(event='tribes_action_succeeded').exists()
    assert not AnalyticsEvent.objects.filter(event='tribes_first_productive_action').exists()


def test_organizer_enrollment_and_assignment_do_not_activate_the_participant(tribes_game):
    game = tribes_game
    user = baker.make('users.User')
    with actor_request(game['admin']):
        add_participant(game['tournament'].pk, user.pk, actor=game['admin'])
        add_participant(game['tournament'].pk, user.pk, actor=game['admin'])
        assign_participant(game['tournament'].pk, user.pk, game['alice_tribe'], actor=game['admin'])
    assert AnalyticsEvent.objects.filter(event='tribes_participant_enrolled').count() == 1
    assert AnalyticsEvent.objects.filter(event='tribes_participant_assigned').count() == 1
    for event in AnalyticsEvent.objects.all():
        assert event.distinct_id == str(game['admin'].pk)
        assert event.properties['participant_id'] == user.pk
        assert event.properties['activity_type'] == 'organizer'
        assert event.properties['internal_traffic']
        assert 'A private tribe name' not in str(event.properties)
    assert not AnalyticsEvent.objects.filter(event='tribes_first_productive_action').exists()


def test_analytics_database_failure_does_not_break_receipt_or_game_state(active_game):
    game = active_game
    track(game['alice'])
    with patch('thenewboston.product_analytics.events.AnalyticsEvent.objects.get_or_create', side_effect=DatabaseError):
        state = queue_work(game)
    assert len(state['jobs']) == 1
    assert ActionReceipt.objects.filter(tournament=game['tournament'], action='queue_job').count() == 1
    assert not AnalyticsEvent.objects.exists()


def test_outer_rollback_discards_game_state_receipt_and_outbox(active_game):
    game = active_game
    user = game['alice_wallet'].owner
    request_id = uuid4()
    with actor_request(user), pytest.raises(RuntimeError), transaction.atomic():
        perform_action(
            user,
            {'tournament_id': game['tournament'].pk, 'request_id': str(request_id), 'action': 'message', 'text': 'Hi'},
        )
        raise RuntimeError('Roll back the action')
    assert not ActionReceipt.objects.filter(request_id=request_id).exists()
    assert not AnalyticsEvent.objects.exists()


def test_analytics_disabled_does_not_change_actions(active_game, settings):
    settings.POSTHOG_ENABLED = False
    track(active_game['alice'])
    queue_work(active_game)
    assert not AnalyticsEvent.objects.exists()
    assert not GameAnalyticsContext.objects.exists()


@pytest.mark.parametrize('legacy_job', [False, True])
def test_pack_full_completion_keeps_actual_output_and_original_duration_once(country_game, legacy_job):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'timber': 10}, personal={'stone': 90})
    with freeze_time(game['start']), actor_request(game['alice']):
        gather = act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])['jobs'][-1]
        craft = act(game, 'queue_job', kind='craft', item='lumber', quantity=5)['jobs'][-1]
    if legacy_job:
        tournament = fresh(game)
        for job in tournament.state['jobs']:
            job.pop('planned_duration_seconds', None)
        tournament.save(update_fields=['state'])
    with freeze_time(game['start'] + timedelta(hours=3)):
        advance_tournament(game['tournament'].pk)
        advance_tournament(game['tournament'].pk)
        tournament = fresh(game)
        record_completed_work(tournament, tournament.state['jobs'])
    events = AnalyticsEvent.objects.filter(event='tribes_work_completed')
    assert events.count() == 2
    stopped = events.get(properties__job_id=gather['id'])
    assert stopped.properties['completion_outcome'] == 'pack_full'
    assert stopped.properties['item'] == 'timber'
    assert stopped.properties['quantity_produced'] == 10
    assert stopped.properties['planned_duration_seconds'] == 7200
    assert stopped.properties['actual_duration_seconds'] == 3600
    assert stopped.occurred_at == game['start'] + timedelta(hours=1)
    assert stopped.properties['activity_type'] == 'background'
    assert '$session_id' not in stopped.properties
    finished = events.get(properties__job_id=craft['id'])
    assert finished.properties['completion_outcome'] == 'finished'
    assert finished.properties['quantity_produced'] == 5
    assert finished.properties['planned_duration_seconds'] == finished.properties['actual_duration_seconds'] == 600


def test_gather_queued_with_full_pack_records_zero_output_once_after_identity_exists(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, personal={'stone': 100})
    request_id = uuid4()
    with freeze_time(game['start']), actor_request(game['alice']):
        for _ in range(2):
            state = act(
                game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'], request_id=request_id
            )
    event = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert event.properties['completion_outcome'] == 'pack_full'
    assert event.properties['job_id'] == state['jobs'][-1]['id']
    assert event.properties['quantity_produced'] == 0
    assert event.properties['planned_duration_seconds'] == 7200
    assert event.properties['actual_duration_seconds'] == 0
    assert event.distinct_id == str(game['alice'].pk)
    assert AnalyticsEvent.objects.filter(event='tribes_work_queued').count() == 1


def test_action_that_fills_pack_records_partial_gather_completion(country_game):
    game = country_game
    plot, _ = resource_plot(game, 'timber')
    seed_goods(game, inventory={'stone': 5}, personal={'stone': 90})
    with freeze_time(game['start']), actor_request(game['alice']):
        act(game, 'queue_job', kind='gather', item='timber', hours=2, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(minutes=30)), actor_request(game['alice']):
        act(game, 'transfer_items', item='stone', quantity=5, source='tribe', destination='personal')
        advance_tournament(game['tournament'].pk)
    event = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert event.properties['completion_outcome'] == 'pack_full'
    assert event.properties['quantity_produced'] == 5
    assert event.properties['planned_duration_seconds'] == 7200
    assert event.properties['actual_duration_seconds'] == 1800


@pytest.mark.parametrize('waiting', [False, True])
@pytest.mark.parametrize('legacy_job', [False, True])
def test_speed_up_preserves_planned_duration_without_counting_queue_wait(country_game, waiting, legacy_job):
    game = country_game
    seed_goods(game, inventory={'timber': 20, 'stone': 20})
    plot = land(game)
    with freeze_time(game['start']), actor_request(game['alice']):
        if waiting:
            act(game, 'queue_job', kind='gather', item='wheat', hours=1, plot_id=plot['id'])
        build = act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)['jobs'][-1]
    if legacy_job:
        tournament = fresh(game)
        tournament.state['jobs'][-1].pop('planned_duration_seconds')
        tournament.save(update_fields=['state'])
    request_id = uuid4()
    with freeze_time(game['start'] + timedelta(minutes=10)), actor_request(game['alice']):
        act(game, 'speed_up', job_id=build['id'], request_id=request_id)
        act(game, 'speed_up', job_id=build['id'], request_id=request_id)
        advance_tournament(game['tournament'].pk)
    event = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert event.properties['completion_outcome'] == 'finished'
    assert event.properties['item'] == 'farm'
    assert event.properties['quantity_produced'] == 1
    assert event.properties['planned_duration_seconds'] == 3600
    assert event.properties['actual_duration_seconds'] == (0 if waiting else 600)
    assert event.properties['activity_type'] == 'background'


def test_direct_completion_recorder_excludes_cancelled_jobs_and_raw_job_fields(active_game):
    game = active_game
    track(game['alice'])
    state = queue_work(game)
    job = state['jobs'][-1]
    action(game['alice'], game['tournament'], 'cancel_job', job_id=job['id'])
    game['tournament'].refresh_from_db()
    record_completed_work(game['tournament'], game['tournament'].state['jobs'])
    assert not AnalyticsEvent.objects.filter(event='tribes_work_completed').exists()
    secret = 'Private free text'
    record_completed_work(
        game['tournament'],
        [{**job, 'status': 'completed', 'completed': 3, 'item': secret, 'kind': secret, 'message': secret}],
    )
    event = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert event.properties['item'] == event.properties['work_kind'] == 'unknown'
    assert secret not in str(event.properties)
    assert set(event.properties) == {
        'game',
        'tournament_id',
        'tournament_phase',
        'activity_type',
        'job_id',
        'work_kind',
        'completion_outcome',
        'item',
        'quantity_produced',
        'planned_duration_seconds',
        'actual_duration_seconds',
        'analytics_version',
        'event_source',
        'internal_traffic',
        'auth_state',
        'user_id',
        'profile_url',
        '$set',
    }


def test_research_completion_retains_its_known_work_kind(active_game):
    game = active_game
    track(game['alice'])
    state = queue_work(game)
    job = state['jobs'][-1]
    game['tournament'].refresh_from_db()
    record_completed_work(
        game['tournament'],
        [{**job, 'status': 'completed', 'completed': 1, 'item': 'nuclear_warhead', 'kind': 'research'}],
    )
    event = AnalyticsEvent.objects.get(event='tribes_work_completed')
    assert event.properties['work_kind'] == 'research'
    assert event.properties['item'] == 'nuclear_warhead'
