"""What the activity record and refusals say: the player does the work, there is no separate worker."""

from datetime import timedelta

import pytest
from django.utils import timezone
from freezegun import freeze_time

from thenewboston.tribes.models import Activity

from .test_integrity import action, seed_army
from .test_worker_queue import home_plot, stock_warehouse

pytestmark = pytest.mark.django_db(transaction=True)


def record(game, tribe):
    """A tribe's activity entries, newest first."""
    return list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=game[tribe])
        .order_by('-id')
        .values_list('text', flat=True)
    )


def test_cancelling_names_the_work_that_was_dropped(active_game):
    game = active_game
    tournament, plot = game['tournament'], home_plot(game)
    now = timezone.now()
    with freeze_time(now):
        state = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=4)
        gathering = state['jobs'][-1]['id']
    with freeze_time(now + timedelta(hours=1, seconds=1)):
        action(game['alice'], tournament, 'cancel_job', job_id=gathering)
        # A quarter of the forty was gathered and stays; the entry names the thirty that will not come
        assert record(game, 'alice_tribe')[0] == 'Cancelled 30 wheat (gather); finished work was kept.'
        stock_warehouse(game, timber=20)
        state = action(game['alice'], tournament, 'queue', kind='craft', item='lumber', quantity=10, plot_id=plot['id'])
        lumber = next(job for job in state['jobs'] if job['item'] == 'lumber')
        action(game['alice'], tournament, 'cancel_job', job_id=lumber['id'])
        assert record(game, 'alice_tribe')[0] == (
            'Cancelled 10 lumber (craft); finished work was kept and unused materials went back to the warehouse.'
        )


def test_refusals_speak_to_the_player_and_never_of_a_worker(active_game):
    game = active_game
    tournament, plot = game['tournament'], home_plot(game)
    with freeze_time(timezone.now()):
        for _ in range(2):
            state = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=12)
        refused = action(game['alice'], tournament, 'queue', kind='gather', plot_id=plot['id'], hours=1, expected=400)
        assert 'You can line up at most 24 hours of work.' in str(refused)
        job_id = next(job for job in state['jobs'] if job['status'] == 'queued')['id']
        refused = action(game['bob'], tournament, 'cancel_job', job_id=job_id, expected=403)
        assert 'Only the player who queued this work can cancel it.' in str(refused)
        action(game['alice'], tournament, 'cancel_job', job_id=job_id)
        refused = action(game['alice'], tournament, 'cancel_job', job_id=job_id, expected=400)
        assert 'That work is no longer in the queue.' in str(refused)
    assert not Activity.objects.filter(tournament=tournament, text__icontains='worker').exists()
    assert not Activity.objects.filter(tournament=tournament, text__icontains='assignment').exists()


def test_a_handover_is_written_once_into_each_tribe_it_concerns(active_game):
    game = active_game
    tournament = game['tournament']
    unit_id, plot_id = seed_army(game, quantity=3)
    alice, bob = game['alice_wallet'].owner, game['bob_wallet'].owner
    # Kept in the tribe (here: handed to herself on the same plot), only the sender's line is written
    action(game['alice'], tournament, 'transfer_unit', unit_id=unit_id, recipient_user_id=alice.pk, plot_id=plot_id)
    handovers = [text for text in record(game, 'alice_tribe') if 'catapult' in text]
    assert len(handovers) == 1
    assert handovers[0].startswith(f'Transferred 3 catapult to {alice.username} of ')
    # Given to another tribe, that tribe's record says who received it, by name
    tournament.refresh_from_db()
    other_plot = next(p for p in tournament.state['plots'] if p['tribe_id'] == game['bob_tribe'])
    action(
        game['alice'], tournament, 'transfer_unit', unit_id=unit_id, recipient_user_id=bob.pk, plot_id=other_plot['id']
    )
    assert len([text for text in record(game, 'alice_tribe') if 'catapult' in text]) == 2
    assert [text for text in record(game, 'bob_tribe') if 'catapult' in text] == [
        f'Handed 3 catapult to {bob.username}, who now chooses its target.'
    ]
