"""Tribes outcomes from committed commands and production, never state polling.

Only fixed action/reason categories and authoritative game identifiers enter the
outbox. Message text, tribe names, request bodies and exception text stay out.
"""

from uuid import uuid4

from django.utils.dateparse import parse_datetime

from thenewboston.tribes.models import ActionReceipt
from thenewboston.tribes.rules import ITEMS

from .events import enqueue_event
from .game_context import remember_identity, saved_identity

WORK_KINDS = {'gather', 'craft', 'build', 'upgrade', 'settle', 'repair', 'rearm', 'research'}
WORK_ITEMS = {*ITEMS, 'land'}

PRODUCTIVE_ACTIONS = {
    'queue_job',
    'queue_builds',
    'collect_building',
    'collect_all',
    'collect_resource',
    'set_order',
    'speed_up',
    'purchase_land',
    'create_listing',
    'fill_listing',
    'fill_listings',
    'post_contract',
    'deliver_contract',
    'transfer_items',
    'deploy',
    'move_units',
    'launch_attack',
    'treasury_deposit',
    'treasury_withdraw',
    'upgrade_pack',
}
# Retired commands still establish historical activation, but cannot be recorded
# as a current successful action or accepted as an analytics action category.
HISTORICAL_PRODUCTIVE_ACTIONS = PRODUCTIVE_ACTIONS | {'transfer_tnb', 'transfer_unit', 'queue'}
ACTIONS = PRODUCTIVE_ACTIONS | {
    'cancel_job',
    'cancel_builds',
    'move_job',
    'demolish_building',
    'demolish_buildings',
    'vote',
    'join_country',
    'grant_asset_access',
    'apply_join',
    'invite',
    'accept_invite',
    'approve_join',
    'reject_join',
    'decline_invite',
    'remove_member',
    'start_overthrow',
    'vote_overthrow',
    'cancel_application',
    'cancel_listing',
    'cancel_contract',
    'message',
    'edit_message',
    'delete_message',
    'react_message',
    'pin_message',
    'unpin_message',
}
BLOCK_REASONS = {
    'Add this player to the tournament roster first.': 'not_enrolled',
    'Join a country before starting work or trades.': 'tribe_not_assigned',
    'Join a country before voting.': 'tribe_not_assigned',
    'This tournament has ended.': 'tournament_finished',
    'Production, trading and treasury access open at kickoff.': 'tournament_not_started',
    # Current work errors combine the 24-hour limit and tournament cutoff. Keep
    # one coarse queue category rather than guessing which boundary was hit.
    'Work must finish before the tournament ends and within a 24-hour queue.': 'queue_full',
    'Research must finish before the tournament ends and within a 24-hour queue.': 'queue_full',
    'Your country can research only one recipe at a time.': 'research_busy',
    'Your country already knows this recipe.': 'recipe_known',
    'Reordered work must finish within 24 hours and before tournament end.': 'queue_full',
    'Claim must finish within your queue and before the tournament ends.': 'queue_full',
    'This country needs a free house before accepting another citizen.': 'shelter_full',
    'An elected leader must wait for a successor before moving.': 'leader_must_wait',
    'The leader must wait for a successor before leaving.': 'leader_must_wait',
    'Members cannot be removed while voting is open.': 'election_open',
    'Citizens cannot be removed while a vote to replace the leader is open.': 'overthrow_open',
    'A vote to replace the leader is already open.': 'overthrow_open',
    'An election is open. Vote for the next leader there.': 'election_open',
    'New land or sea must touch your country.': 'non_adjacent_land',
    'This work is already complete or cancelled.': 'assignment_inactive',
    'This building work is already finished.': 'assignment_inactive',
    'Only work that has not started can be moved.': 'assignment_started',
    'Your country needs a finished furnace.': 'facility_required',
    'Your country needs a finished workshop.': 'facility_required',
    'Please wait a moment before sending another message.': 'message_rate_limit',
    'Unknown country game action.': 'unknown_action',
}


def queue_key(tournament_id, job_id):
    # Job IDs are unique within a tournament's JSON state, not globally.
    return f'tribes_queue:{tournament_id}:{job_id}'


def properties(tournament, activity_type):
    return {
        'game': 'tribes',
        'tournament_id': tournament.pk,
        'tournament_phase': tournament.status,
        'activity_type': activity_type,
    }


def record_action(tournament, receipt, queued=()):
    """Record a successful command, and each job it queued: one command can queue several."""
    identity = remember_identity(f'tribes_player:{tournament.pk}:{receipt.actor_id}', receipt.actor_id)
    action = receipt.action if receipt.action in ACTIONS else 'unknown'
    props = {**properties(tournament, 'player'), 'action': action}
    enqueue_event(f'tribes_action:{receipt.pk}', 'tribes_action_succeeded', identity, props, receipt.created_at)
    if (
        receipt.action in PRODUCTIVE_ACTIONS
        and not ActionReceipt.objects.filter(
            tournament_id=tournament.pk,
            actor_id=receipt.actor_id,
            action__in=HISTORICAL_PRODUCTIVE_ACTIONS,
            pk__lt=receipt.pk,
        ).exists()
    ):
        # Receipts, rather than analytics presence, establish first-ever activity,
        # including when telemetry was disabled or the player previously opted out.
        enqueue_event(
            f'tribes_first_productive:{tournament.pk}:{receipt.actor_id}',
            'tribes_first_productive_action',
            identity,
            props,
            receipt.created_at,
        )
    for job in queued:
        identity = remember_identity(queue_key(tournament.pk, job['id']), receipt.actor_id)
        enqueue_event(
            f'tribes_work_queued:{tournament.pk}:{job["id"]}',
            'tribes_work_queued',
            identity,
            {
                **props,
                'job_id': job['id'],
                'work_kind': job['kind'],
                'queue_seconds': max(0, (parse_datetime(job['end_at']) - receipt.created_at).total_seconds()),
            },
            receipt.created_at,
        )
    if receipt.action in ('cancel_job', 'cancel_builds'):
        # Cancellation may empty the queue too; this derived state is not a new
        # player action or a completion. The receipt-backed action is above.
        jobs = [job for job in tournament.state['jobs'] if job['user_id'] == receipt.actor_id]
        if jobs and not any(job['status'] in ('working', 'queued') for job in jobs):
            enqueue_event(
                f'tribes_queue_idle:cancel:{receipt.pk}',
                'tribes_queue_idle',
                {**identity, 'session_id': ''},
                {**properties(tournament, 'background'), 'reason': 'cancelled'},
                receipt.created_at,
            )


def record_completed_work(tournament, completed):
    terminal_jobs = {}
    for job in completed:
        # A cancellation can also empty the queue, but is never a completion.
        if job['status'] != 'completed':
            continue
        identity = saved_identity(queue_key(tournament.pk, job['id']), background=True)
        end = parse_datetime(job['end_at'])
        duration = max(0, (end - parse_datetime(job['start_at'])).total_seconds())
        enqueue_event(
            f'tribes_work_completed:{tournament.pk}:{job["id"]}',
            'tribes_work_completed',
            identity,
            {
                **properties(tournament, 'background'),
                'job_id': job['id'],
                'work_kind': job['kind'] if job['kind'] in WORK_KINDS else 'unknown',
                'completion_outcome': 'pack_full' if job.get('stopped') == 'pack_full' else 'finished',
                'item': job['item'] if job['item'] in WORK_ITEMS else 'unknown',
                'quantity_produced': job['completed'],
                'planned_duration_seconds': job.get('planned_duration_seconds', duration),
                'actual_duration_seconds': duration,
            },
            end,
        )
        previous = terminal_jobs.get(job['user_id'])
        if previous is None or (job['end_at'], job['id']) > (previous['end_at'], previous['id']):
            terminal_jobs[job['user_id']] = job
    for user_id, job in terminal_jobs.items():
        if any(
            item['user_id'] == user_id and item['status'] in ('working', 'queued') for item in tournament.state['jobs']
        ):
            continue
        enqueue_event(
            f'tribes_queue_idle:complete:{tournament.pk}:{job["id"]}',
            'tribes_queue_idle',
            saved_identity(queue_key(tournament.pk, job['id']), background=True),
            {**properties(tournament, 'background'), 'job_id': job['id'], 'reason': 'completed'},
            parse_datetime(job['end_at']),
        )


def record_roster_change(tournament, actor, user_id, *, kind, change_id, tribe_id=None):
    if kind not in {'enrolled', 'assigned'}:
        return
    # An organizer editing a roster does not activate the enrolled player.
    identity = remember_identity(f'tribes_organizer:{tournament.pk}:{actor.pk}', actor.pk)
    enqueue_event(
        f'tribes_participant_{kind}:{change_id}',
        f'tribes_participant_{kind}',
        identity,
        {
            **properties(tournament, 'organizer'),
            'participant_id': user_id,
            'tribe_id': tribe_id,
        },
    )


def rejection_reason(error):
    detail = error.detail
    if isinstance(detail, list) and len(detail) == 1:
        detail = detail[0]
    if isinstance(detail, str):
        if detail in BLOCK_REASONS:
            return BLOCK_REASONS[detail]
        if detail.startswith('Not enough '):
            return 'insufficient_resources'
    return {403: 'permission_denied', 404: 'not_found', 409: 'request_conflict'}.get(
        error.status_code, 'invalid_request'
    )


def record_rejection(user, data, error):
    data = data if isinstance(data, dict) else {}
    tournament_id = data.get('tournament_id')
    if type(tournament_id) is not int or not 1 <= tournament_id <= 1_000_000_000:
        tournament_id = None
    action = data.get('action')
    action = action if isinstance(action, str) and action in ACTIONS else 'unknown'
    identity = remember_identity(f'tribes_player:{tournament_id}:{user.pk}', user.pk)
    enqueue_event(
        # A corrected/retried command can have a different outcome; each rejected
        # attempt is distinct from its eventual successful action receipt.
        f'tribes_action_failed:{uuid4()}',
        'tribes_action_failed',
        identity,
        {
            'game': 'tribes',
            'activity_type': 'player',
            'tournament_id': tournament_id,
            'action': action,
            'reason': rejection_reason(error),
            'status': error.status_code,
        },
    )
